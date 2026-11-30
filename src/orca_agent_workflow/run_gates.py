#!/usr/bin/env python3
"""Run coordinator checks in a disposable local container from a trusted Git ref."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path

from orca_agent_workflow import policy, task_scope

DOCKER = "docker"  # an absolute path on Windows; see main()
GATE_HOME = posixpath.join("/home", "gate")
SIZE_LIMIT_RE = re.compile(r"[1-9][0-9]*[mg]", re.ASCII)
# Secret and local-state paths excluded from gate snapshots even when tracked.
SNAPSHOT_EXCLUDED_DIRS = {".git", ".aws", ".ssh", ".tmp", ".gnupg"}
SNAPSHOT_EXCLUDED_FILES = {
    ".npmrc",
    ".netrc",
    ".pgpass",
    ".pypirc",
    ".credentials",
    ".git-credentials",
}
SNAPSHOT_EXCLUDED_PREFIXES = (".env", "id_rsa", "id_ed25519", "id_ecdsa")
# Backup/key/dump patterns excluded only when untracked so committed project
# fixtures (e.g. data/, test certs, sample dumps) remain available to checks.
UNTRACKED_EXCLUDED_ROOTS = {"backups", "dumps"}
UNTRACKED_EXCLUDED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".bak",
    ".backup",
    ".dump",
    ".sql.gz",
    ".sql.bz2",
    ".sql.xz",
    ".sql.zst",
)


def _validate_size_limit(value: object, field: str) -> str:
    if not isinstance(value, str) or not SIZE_LIMIT_RE.fullmatch(value):
        raise ValueError(f"Gate {field} must be a positive m/g limit")
    return value


def git(root: Path, *args: str) -> bytes:
    return task_scope.git_bytes(root, *args)


PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_DOCKERFILE = PACKAGE_DIR / "gate.Dockerfile"
PRESET_DOCKERFILES: dict[str, Path] = {
    "stdlib": DEFAULT_DOCKERFILE,
    "python-deps": PACKAGE_DIR / "gate-python-deps.Dockerfile",
    "node": PACKAGE_DIR / "gate-node.Dockerfile",
}
PRESET_OPTIONAL_INPUTS: dict[str, tuple[str, ...]] = {
    "stdlib": (),
    "python-deps": ("requirements.txt", "pyproject.toml"),
    "node": ("package.json", "package-lock.json"),
}


def _try_git_show(root: Path, commit: str, relative_path: str) -> bytes | None:
    try:
        return git(root, "show", f"{commit}:{relative_path}")
    except subprocess.CalledProcessError:
        return None


def _read_committed_file(root: Path, commit: str, relative_path: str, ref: str) -> bytes:
    try:
        return git(root, "show", f"{commit}:{relative_path}")
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"Gate build input {relative_path!r} was not found at trusted ref {ref!r} ({commit[:12]})"
        ) from exc


def preset_dockerfile_path(preset: str) -> Path:
    if preset == "stdlib":
        return DEFAULT_DOCKERFILE
    if preset not in PRESET_DOCKERFILES:
        raise ValueError(
            f"Unknown gate preset {preset!r}; choose from {', '.join(PRESET_DOCKERFILES)}"
        )
    return PRESET_DOCKERFILES[preset]


def preset_dockerfile(root: Path, commit: str, preset: str = "stdlib") -> bytes:
    """Read a built-in preset Dockerfile: from the trusted ref when the runtime is in the
    checkout (the kit's source or a vendored copy), so a branch cannot supply its own image."""
    packaged = preset_dockerfile_path(preset).resolve()
    if packaged.is_relative_to(root.resolve()):
        relative = packaged.relative_to(root.resolve()).as_posix()
        return git(root, "show", f"{commit}:{relative}")
    return packaged.read_bytes()


def default_dockerfile(root: Path, commit: str) -> bytes:
    """The runtime's own image: from the trusted ref when the runtime is in the checkout
    (the kit's source or a vendored copy), so a branch cannot supply its own image."""
    return preset_dockerfile(root, commit, "stdlib")


def trusted_config(
    root: Path,
    ref: str,
    *,
    preset: str | None = None,
    dockerfile: str | None = None,
    inputs: list[str] | tuple[str, ...] | None = None,
) -> tuple[dict, dict[str, bytes]]:
    if preset is not None and dockerfile is not None:
        raise ValueError("Cannot combine --preset and --dockerfile")
    if preset is not None and preset not in PRESET_DOCKERFILES:
        raise ValueError(
            f"Unknown gate preset {preset!r}; choose from {', '.join(PRESET_DOCKERFILES)}"
        )
    # Freeze ref to a full commit before reading config, Dockerfile or inputs.
    try:
        commit = git(root, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"Could not resolve trusted ref {ref!r} to a commit; pass --base <branch-or-sha> "
            "(for example: --base main or --base HEAD)"
        ) from exc
    base = policy.try_base_config(
        root, commit, reader=lambda r, c, p: git(r, "show", f"{c}:{p}")
    )
    workflow = base[1] if base is not None else None
    config = dict((workflow.get("gates") or {}) if workflow is not None else {})
    if workflow is not None:
        project = workflow.get("project")
        project_checks = project.get("checks") if isinstance(project, dict) else None
        if project_checks is not None:
            if not isinstance(project_checks, list) or any(
                not isinstance(c, str) or not c.strip() for c in project_checks
            ):
                raise ValueError("project.checks must be a list of non-empty commands")
            if project_checks:
                config["checks"] = list(project_checks)

    cli_inputs = list(inputs) if inputs is not None else []
    if len(cli_inputs) != len(set(cli_inputs)):
        raise ValueError("Gate build inputs must be unique")
    for path in cli_inputs:
        task_scope.relative(path)

    files: dict[str, bytes] = {}
    if dockerfile is not None:
        task_scope.relative(dockerfile)
        paths = [dockerfile, *cli_inputs]
        if len(paths) != len(set(paths)):
            raise ValueError("Gate build inputs must be unique")
        for path in paths:
            files[path] = _read_committed_file(root, commit, path, ref)
        config["dockerfile"] = dockerfile
        config["inputs"] = list(cli_inputs)
    elif preset is not None or workflow is None:
        selected_preset = preset if preset is not None else "stdlib"
        if "Dockerfile" in cli_inputs:
            raise ValueError("Use --dockerfile instead of passing Dockerfile as --input")
        config["dockerfile"] = "Dockerfile"
        files["Dockerfile"] = preset_dockerfile(root, commit, selected_preset)
        effective_inputs: list[str] = []
        cli_input_set = set(cli_inputs)
        for optional_path in PRESET_OPTIONAL_INPUTS[selected_preset]:
            if optional_path in cli_input_set:
                continue
            data = _try_git_show(root, commit, optional_path)
            if data is not None:
                effective_inputs.append(optional_path)
                files[optional_path] = data
        for path in cli_inputs:
            effective_inputs.append(path)
            files[path] = _read_committed_file(root, commit, path, ref)
        config["inputs"] = effective_inputs
    else:
        cfg_inputs = config.get("inputs", [])
        if not isinstance(cfg_inputs, list):
            raise ValueError("Unsupported gate configuration")
        combined_inputs = [*cfg_inputs, *cli_inputs]
        if cli_inputs:
            config["inputs"] = combined_inputs
        if config.get("dockerfile") is None:
            # The pinned runtime's standard-library image; a project names its own to change it.
            if "Dockerfile" in combined_inputs:
                raise ValueError("Name the project's Dockerfile in gates.dockerfile")
            config["dockerfile"] = "Dockerfile"
            files["Dockerfile"] = default_dockerfile(root, commit)
            paths = list(combined_inputs)
        else:
            paths = [config["dockerfile"], *combined_inputs]
        if len(paths) != len(set(paths)):
            raise ValueError("Gate build inputs must be unique")
        for path in paths:
            task_scope.relative(path)
            files[path] = _read_committed_file(root, commit, path, ref)

    timeout = config.get("timeout_seconds", 900)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("Gate timeout must be an integer from 1 to 3600 seconds")
    _validate_size_limit(config.get("memory", "2g"), "memory")
    _validate_size_limit(config.get("work_tmpfs_size", "512m"), "work_tmpfs_size")
    return config, files


def image_tag(config: dict, files: dict[str, bytes]) -> str:
    """Content-addressed tag from the Dockerfile path/content and declared build inputs."""
    dockerfile = config["dockerfile"]
    inputs = config.get("inputs", [])
    build_paths = [dockerfile, *inputs]
    digest = hashlib.sha256()
    digest.update(b"dockerfile\0" + dockerfile.encode() + b"\0")
    for path in sorted(set(build_paths)):
        data = files[path]
        digest.update(path.encode() + b"\0" + len(data).to_bytes(8, "big") + data)
    return "orca-workflow-gates:" + digest.hexdigest()[:20]


def default_ref(root: Path) -> str:
    """The remote's default branch: reviewed build inputs, never the branch under test."""
    try:
        ref = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").decode().strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            "Could not find origin's default branch; pass --ref or --base with the reviewed "
            "branch or commit (for example: --base main or --base HEAD)"
        ) from exc
    return ref


def index_entries(root: Path) -> dict[str, str]:
    """Git index mode strings (e.g. '100644', '100755', '120000', '160000') by path."""
    entries: dict[str, str] = {}
    for entry in git(root, "ls-files", "-s", "-z").split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            entries[name.decode()] = meta.split(b" ", 1)[0].decode()
    return entries


def index_modes(root: Path) -> dict[str, int]:
    """Executable bits as Git records them; Windows working trees do not carry them."""
    return {
        name: 0o755 if mode == "100755" else 0o644
        for name, mode in index_entries(root).items()
    }


def snapshot_exclusion_reason(name: str, *, tracked: bool = False) -> str | None:
    """Return why a checkout path must be omitted from a gate snapshot, or None to include."""
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        return "unsafe path"
    if Path(name).is_absolute() or any(s in ("", ".", "..") for s in name.split("/")):
        return "unsafe path"
    if task_scope.WINDOWS:
        for segment in name.split("/"):
            if task_scope.windows_name_problem(segment):
                return "unsafe Windows path"
    parts = tuple(s.casefold() for s in name.split("/"))
    if any(s in SNAPSHOT_EXCLUDED_DIRS for s in parts):
        return "secret or local-state directory"
    if any(
        s in SNAPSHOT_EXCLUDED_FILES or s.startswith(SNAPSHOT_EXCLUDED_PREFIXES)
        for s in parts
    ):
        return "secret or credential file"
    if not tracked:
        if parts[0] in UNTRACKED_EXCLUDED_ROOTS:
            return "untracked local data root"
        if any(s.endswith(UNTRACKED_EXCLUDED_SUFFIXES) for s in parts):
            return "untracked key or backup file"
    return None


def _safe_symlink_target(root: Path, name: str, path: Path) -> tuple[str, str | None]:
    """Validate that a symlink is relative and stays strictly within root.

    Returns (posix_linkname, resolved_relative_posix_or_None_if_root).
    Raises ValueError for absolute, escaping, or invalid symlinks.
    """
    error = f"Gate snapshots support regular files and safe relative symlinks only: {name}"
    raw = os.readlink(path)
    if not raw or "\x00" in raw:
        raise ValueError(error)
    if task_scope.WINDOWS:
        if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw):
            raise ValueError(error)
        linkname = raw.replace("\\", "/")
    else:
        if "\\" in raw or raw.startswith("/"):
            raise ValueError(error)
        linkname = raw
    if Path(linkname).is_absolute():
        raise ValueError(error)
    parts = name.split("/")[:-1]
    for segment in linkname.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                raise ValueError(error)
            parts.pop()
        else:
            parts.append(segment)
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(error) from exc
    if not resolved.is_relative_to(root):
        raise ValueError(error)
    rel = resolved.relative_to(root).as_posix()
    return linkname, None if rel == "." else rel


def checkout_archive(root: Path) -> bytes:
    """Copy regular checkout files and safe relative symlinks; omit secrets and submodules."""
    root = root.resolve()
    names = git(root, "ls-files", "-z", "-c", "-o", "--exclude-standard").split(b"\0")
    entries = index_entries(root)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for raw in sorted(set(names)):
            if not raw:
                continue
            name = raw.decode()
            git_mode = entries.get(name)
            tracked = git_mode is not None
            if git_mode == "160000":
                print(
                    f"gate-sandbox: warning: skipping git submodule in gate snapshot: {name}",
                    file=sys.stderr,
                )
                continue
            reason = snapshot_exclusion_reason(name, tracked=tracked)
            if reason is not None:
                if tracked:
                    print(
                        f"gate-sandbox: warning: omitted tracked file from gate snapshot: {name} ({reason})",
                        file=sys.stderr,
                    )
                continue
            path = root / name
            if not path.exists() and not path.is_symlink():
                continue
            if path.parent.resolve() != path.parent:
                raise ValueError(
                    f"Gate snapshots support regular files and safe relative symlinks only: {name}"
                )
            if path.is_symlink():
                linkname, target_rel = _safe_symlink_target(root, name, path)
                if target_rel is not None:
                    target_reason = snapshot_exclusion_reason(
                        target_rel, tracked=target_rel in entries
                    )
                    if target_reason is not None:
                        if tracked:
                            print(
                                f"gate-sandbox: warning: omitted tracked symlink to excluded path: {name} -> {linkname} ({target_reason})",
                                file=sys.stderr,
                            )
                        continue
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = linkname
                info.mode = 0o777
                archive.addfile(info)
                continue
            if path.resolve() != path or not path.is_file():
                raise ValueError(
                    f"Gate snapshots support regular files and safe relative symlinks only: {name}"
                )
            info = archive.gettarinfo(path, arcname=name)
            if tracked:
                info.mode = 0o755 if git_mode == "100755" else 0o644
            elif task_scope.WINDOWS:
                info.mode = 0o644  # untracked and no executable bit to read
            with path.open("rb") as data:
                archive.addfile(info, data)
    return stream.getvalue()


def is_local_docker_endpoint(endpoint: object) -> bool:
    """True only for local Unix socket or local Windows named pipe endpoints."""
    if not isinstance(endpoint, str) or any(c in endpoint for c in "\x00\r\n"):
        return False
    if endpoint.startswith("unix://"):
        path = endpoint[len("unix://") :]
        return path.startswith("/") and len(path) > 1
    if endpoint.startswith("npipe://"):
        path = endpoint[len("npipe://") :]
        return path.startswith(("//./pipe/", "./pipe/")) and len(path.rsplit("/", 1)[-1]) > 0
    return False


def ensure_local_docker() -> None:
    host = os.environ.get("DOCKER_HOST")
    if host is not None and host != "":
        if not is_local_docker_endpoint(host):
            raise ValueError("This starter runs gates only on a local Docker endpoint")
        return
    result = subprocess.run(
        [DOCKER, "context", "inspect"], capture_output=True, text=True, check=True
    )
    contexts = json.loads(result.stdout)
    if not isinstance(contexts, list) or not contexts:
        raise ValueError("This starter runs gates only on a local Docker endpoint")
    endpoint = contexts[0]["Endpoints"]["docker"]["Host"]
    if not is_local_docker_endpoint(endpoint):
        raise ValueError("This starter runs gates only on a local Docker endpoint")


def run_gate(tag: str, snapshot: bytes, command: str, config: dict) -> None:
    memory = _validate_size_limit(config.get("memory", "2g"), "memory")
    work_tmpfs_size = _validate_size_limit(config.get("work_tmpfs_size", "512m"), "work_tmpfs_size")
    name = "orca-gate-" + uuid.uuid4().hex
    args = [
        DOCKER,
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--user",
        "10001:10001",
        "--memory",
        memory,
        "--pids-limit",
        "256",
        "--cpus",
        "2",
        "--tmpfs",
        f"/work:rw,nosuid,nodev,size={work_tmpfs_size},uid=10001,gid=10001",
        "--tmpfs",
        f"{GATE_HOME}:rw,nosuid,nodev,size=256m,uid=10001,gid=10001",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
        tag,
        "sh",
        "-c",
        f'[ -w "${{HOME:-/}}" ] || export HOME={GATE_HOME}; tar --no-same-owner -xf - -C /work && cd /work && exec sh -c "$1"',
        "sh",
        command,
    ]
    try:
        result = subprocess.run(args, input=snapshot, timeout=config.get("timeout_seconds", 900))
        if result.returncode:
            raise ValueError(f"Gate exited {result.returncode}: {command}")
    finally:
        # Exact unique owned name only; never prune containers or kill by process name.
        subprocess.run(
            [DOCKER, "rm", "--force", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ref",
        "--base",
        dest="ref",
        default=os.environ.get("GATE_DEPS_REF"),
        help="Reviewed ref/base for gate build inputs (default: origin's default branch)",
    )
    parser.add_argument(
        "--preset",
        choices=tuple(PRESET_DOCKERFILES),
        default=None,
        help=(
            "Built-in gate image preset (default: stdlib when standalone without "
            ".agents/workflow.json)"
        ),
    )
    parser.add_argument(
        "--dockerfile",
        default=None,
        metavar="PATH",
        help="Repo-relative Dockerfile path read strictly from --base/--ref",
    )
    parser.add_argument(
        "--input",
        dest="inputs",
        action="append",
        default=[],
        metavar="PATH",
        help="Additional repo-relative build input read strictly from --base/--ref (repeatable)",
    )
    parser.add_argument(
        "--cmd",
        dest="cmd_commands",
        action="append",
        default=[],
        metavar="COMMAND",
        help="Check command to run inside the isolated gate container (repeatable)",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("commands", nargs="*")
    args = parser.parse_args()
    try:
        root = Path(
            subprocess.check_output(
                [task_scope.git_executable(), "rev-parse", "--show-toplevel"], text=True
            ).strip()
        ).resolve()
        global DOCKER
        if task_scope.WINDOWS:
            # Never the checkout's own docker.exe, which bare-name lookup would find first.
            try:
                DOCKER = task_scope.host_executable("docker", root)
            except FileNotFoundError:
                raise ValueError("docker.exe was not found on PATH; install Docker Desktop")
        elif not shutil.which("docker"):
            raise ValueError("docker was not found on PATH; install and start Docker Desktop")
        ensure_local_docker()
        ref = args.ref or default_ref(root)
        extra_kwargs: dict[str, object] = {}
        if args.preset is not None:
            extra_kwargs["preset"] = args.preset
        if args.dockerfile is not None:
            extra_kwargs["dockerfile"] = args.dockerfile
        if args.inputs:
            extra_kwargs["inputs"] = list(args.inputs)
        config, files = trusted_config(root, ref, **extra_kwargs)
        commands = [*args.cmd_commands, *args.commands]
        if not commands and not args.self_test:
            commands = list(config.get("checks") or [])
        if any(not command.strip() for command in commands):
            raise ValueError("Gate check commands must be non-empty")
        if not commands and not args.self_test:
            raise ValueError(
                'Provide at least one check or --self-test (pass --cmd "<command>", '
                "positional commands, or configure project.checks in .agents/workflow.json)"
            )
        tag = image_tag(config, files)
        if subprocess.run(
            [DOCKER, "image", "inspect", tag],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode:
            with tempfile.TemporaryDirectory(prefix="orca-gate-build-") as directory:
                context = Path(directory)
                for path, data in files.items():
                    destination = context / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(data)
                print("Building trusted gate image; this build step uses network.", flush=True)
                subprocess.run(
                    [
                        DOCKER,
                        "build",
                        "-f",
                        str(context / config["dockerfile"]),
                        "-t",
                        tag,
                        str(context),
                    ],
                    check=True,
                    timeout=900,
                )
        snapshot = checkout_archive(root)
        if args.self_test:
            tests = [
                "python -c 'import sys; assert sys.flags.safe_path; print(\"safe import path: PASS\")'",
                'python -c \'import socket; s=socket.socket(); s.settimeout(2); r=s.connect_ex(("1.1.1.1",53)); s.close(); assert r != 0; print("network denial: PASS")\'',
                'python -c \'import os,re; assert not [k for k in os.environ if re.search("token|secret|password|api_key|aws_|anthropic|openai",k,re.I)]; print("credential environment: PASS")\'',
            ]
            for command in tests:
                run_gate(tag, snapshot, command, config)
            print("Gate self-test: PASS", flush=True)
        for command in commands:
            print("Gate:", command, flush=True)
            run_gate(tag, snapshot, command, config)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"gate-sandbox: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
