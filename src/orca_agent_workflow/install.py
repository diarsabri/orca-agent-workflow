"""Install the workflow's project files; preview by default, never replace existing files."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

from orca_agent_workflow import (
    __version__,
    adoption,
    executables,
    native,
    providers,
    review_gate,
    task_scope,
)

PACKAGE = Path(__file__).resolve().parent
TEMPLATE = PACKAGE / "template"
# Template paths drop leading dots so packaging keeps them; these names regain theirs.
DOTTED = {"agents", "claude", "opencode", "githooks", "gitignore", "gitattributes"}
OPTIONAL = {"opencode": "opencode/", "pre-push-hook": "githooks/"}
EXECUTABLE = {".agents/workflow.py", ".githooks/pre-push"}
RULE_FILES = {".gitignore", ".gitattributes"}  # existing files get the missing lines appended
RUNTIME = ".agents/runtime/orca_agent_workflow"
MERGE_FOLDER = ".tmp/orca-agent-workflow/merge"
KIT_DOCS = "https://github.com/diarsabri/orca-agent-workflow/blob/"
REPOSITORY_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)
MINIMAL_PATHS = (task_scope.CONFIG, ".gitignore", "AGENTS.md")
MINIMAL_GITIGNORE = b"# Orca agent workflow\n.tmp/\n"
PLUGIN_HINTS = {
    "claude": [
        "claude plugin marketplace add diarsabri/orca-agent-workflow",
        "claude plugin install orca-agent-workflow@orca-agent-workflow",
    ],
    "codex": "Install the Codex plugin from diarsabri/orca-agent-workflow (.codex-plugin/plugin.json) or via npx skills",
    "skills": "npx skills add diarsabri/orca-agent-workflow",
}


def render_minimal_agents_md(version: str = __version__) -> bytes:
    """Compact shared agent contract for minimal-footprint repositories."""
    docs_url = f"{KIT_DOCS}v{version}/"
    cli = f"uvx orca-agent-workflow@{version}"
    lines = [
        "# Shared agent contract",
        "",
        "Read `.agents/workflow.json` for this project's identity, verification commands, and role policy.",
        'This repository uses the minimal Orca Agent Workflow layout (`install_mode: "minimal"`).',
        f"Run workflow commands through `{cli}` and install workflow skills per user via",
        "the Claude/Codex plugin or `npx skills add diarsabri/orca-agent-workflow`.",
        f"Workflow reference: {docs_url}docs/architecture.md",
        "",
        "## Default task routing",
        "",
        "Honor an explicit worker/reviewer assignment, scoped manifest, or Task/Dispatch IDs",
        "first; those sessions stay in their assigned role and never start nested orchestration.",
        "Otherwise, use the current session as coordinator. For substantive implementation",
        "requests (features, substantial fixes, refactors), follow the installed `start-task`",
        "skill automatically; continue existing tasks in place rather than opening a new worktree",
        "on every message. Answer questions, read-only investigations, and small low-risk edits",
        "directly under the boundaries below.",
        "",
        "## Shared boundaries",
        "",
        "- Inspect Git status and preserve existing work before editing. Use feature branches,",
        "  commit only scoped changes, and push only when authorized; PR merges belong to the user.",
        "- A cold implementation worker requires an explicitly user-approved, committed spec under",
        "  `specs/` first. Workers read/write only approved files through the probed scoped broker",
        "  with no shell, network, commits, or recursive delegation.",
        "- Resolve roles from `.agents/workflow.json` and run project checks through the isolated",
        f"  gate runner (`{cli} gate`). Meaningful delegated changes require a fresh independent",
        f"  review (`{cli} review`), preferring a reviewer provider different from the planner's.",
        "- Keep credentials, provider state, raw transcripts, and ignored review evidence (`.tmp/`)",
        "  out of Git. Keep living docs aligned with behavior and report verification limits.",
        "",
        "Run this project's configured checks from `.agents/workflow.json`. For workflow-only",
        f"changes, run `{cli} check`.",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def destination(stored: str) -> str:
    first, _, rest = stored.partition("/")
    first = "." + first if first in DOTTED else first
    return f"{first}/{rest}" if rest else first


def template_files(optional: tuple[str, ...] = ()) -> dict[str, Path]:
    """Installed path -> template source, for the default files and requested groups."""
    unknown = set(optional) - set(OPTIONAL)
    if unknown:
        raise ValueError("Unknown optional files: " + ", ".join(sorted(unknown)))
    files = {}
    for source in sorted(TEMPLATE.rglob("*")):
        stored = source.relative_to(TEMPLATE).as_posix()
        if not source.is_file() or "__pycache__" in stored:
            continue
        group = next((g for g, prefix in OPTIONAL.items() if stored.startswith(prefix)), None)
        if group is None or group in optional:
            files[destination(stored)] = source
    return files


def runtime_files() -> dict[str, Path]:
    """The package itself, for `--vendor`: the launcher then prefers this copy."""
    return {
        f"{RUNTIME}/{source.relative_to(PACKAGE).as_posix()}": source
        for source in sorted(PACKAGE.rglob("*"))
        if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc"
    }


def load(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object in {path.name}")
    return value


def detect(root: Path) -> tuple[str, list[str]]:
    """Suggestions only: never run application commands or install dependencies."""
    if (root / "package.json").is_file():
        try:
            package = load(root / "package.json")
        except (OSError, ValueError):
            return "node", []
        raw_manager = package.get("packageManager")
        manager = raw_manager.split("@")[0] if isinstance(raw_manager, str) else "npm"
        if manager not in ("npm", "pnpm", "yarn", "bun"):
            manager = "npm"
        scripts = package.get("scripts")
        if not isinstance(scripts, dict):
            return "node", []
        return "node", [
            f"{manager} run {key}"
            for key in ("check", "test")
            if isinstance(scripts.get(key), str) and scripts[key].strip()
        ]
    if (
        (root / "pyproject.toml").is_file()
        or any(p.is_file() for p in root.glob("*.py"))
        or (root / "tests").is_dir()
    ):
        # Only suggest unittest when a real test module explicitly imports it.
        tests = [p for p in (root / "tests").glob("test*.py") if p.is_file()]
        unittest_tests = False
        if tests:
            try:
                unittest_tests = all(
                    "import unittest" in p.read_text(encoding="utf-8") for p in tests
                )
            except (OSError, UnicodeDecodeError):
                unittest_tests = False
        return "python", ["python3 -m unittest discover -s tests"] if unittest_tests else []
    return "other", []


def _has_executable(name: str, target: Path) -> bool:
    try:
        adapter = providers.get_provider(name)
        if adapter is not None:
            adapter.resolve_executable(target)
        else:
            executables.host_executable(name, target)
        return True
    except (FileNotFoundError, ValueError):
        return False


def _valid_repository(value: str) -> bool:
    parts = value.split("/")
    return len(parts) >= 2 and all(
        REPOSITORY_SEGMENT.fullmatch(part) and part not in (".", "..") for part in parts
    )


def parse_remote_repository(remote: str) -> str | None:
    """Extract owner/name (or group/subgroup/name) from GitHub, GitLab, Bitbucket, GHE, or SSH remotes."""
    remote = remote.strip()
    if not remote:
        return None
    path: str | None = None
    if "://" in remote:
        parsed = urllib.parse.urlparse(remote)
        if (
            parsed.scheme not in ("https", "http", "ssh", "git")
            or not parsed.netloc
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            return None
        path = parsed.path
    else:
        # SCP-like syntax: [user@]host:path (reject single-letter Windows drive prefixes like C:\...).
        match = re.fullmatch(r"(?:[^@:/\\\s]+@)?([A-Za-z0-9_.-]{2,}):(.+)", remote)
        if match:
            path = match.group(2)
    if not path:
        return None
    cleaned = path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip("/")
    return cleaned if _valid_repository(cleaned) else None


def origin_repository(target: Path) -> str | None:
    if not (target / ".git").exists():
        return None
    try:
        git = executables.git_executable(target)
        result = subprocess.run(
            [git, "-C", str(target), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_remote_repository(result.stdout)


def render_config(target: Path, args: argparse.Namespace) -> bytes:
    """A new project's .agents/workflow.json; an existing one is never rewritten."""
    config = json.loads((TEMPLATE / "agents/workflow.json").read_text(encoding="utf-8"))
    stack, checks = detect(target) if target.exists() else ("other", [])
    default_name = target.name.replace("-", " ").replace("_", " ").strip().title() or "Project"
    name = args.name if args.name is not None else default_name
    default_slug = re.sub(r"[^a-z0-9]+", "-", target.name.lower()).strip("-") or "project"
    repository = args.repository or origin_repository(target) or f"local/{default_slug}"
    if not name.strip() or "\n" in name or "\r" in name:
        raise ValueError("Use a non-empty, single-line project name")
    if not _valid_repository(repository):
        raise ValueError("Repository must be owner/name")
    checks = args.check if args.check is not None else checks
    if any(not isinstance(c, str) or not c.strip() for c in checks):
        raise ValueError("Verification commands must be non-empty")
    coordinators = providers.coordinator_agents()
    agent = args.coordinator or next(
        (name for name in coordinators if _has_executable(name, target)),
        coordinators[0] if coordinators else "claude",
    )
    model = next(
        (
            p.get("model")
            for p in config["roles"].get("planner", [])
            if isinstance(p, dict) and p.get("agent") == agent and p.get("enabled") is True
        ),
        None,
    )
    if model is None:
        raise ValueError(f"No enabled planner profile for coordinator {agent!r} in template")
    if not providers.exact_model(agent, model, role="coordinator"):
        raise ValueError("The default coordinator profile needs an exact model ID")
    antigravity_planner = getattr(args, "antigravity_planner", None)
    if antigravity_planner is not None:
        config["roles"]["planner"].append({
            "agent": "antigravity", "model": antigravity_planner, "enabled": True,
        })
    config["runtime"]["version"] = __version__
    if getattr(args, "minimal", False):
        config["runtime"]["install_mode"] = "minimal"
    config["project"] = {
        "name": name,
        "repository": repository,
        "stack": args.stack or stack,
        "checks": checks,
        "coordinator": {"agent": agent, "model": model},
    }
    return (json.dumps(config, indent=2) + "\n").encode()


def proposed(relative: str, source: Path) -> bytes:
    data = source.read_bytes()
    if relative.endswith(".md"):
        # Kit docs as they were for this version, not as they are on main today.
        data = data.replace(
            (KIT_DOCS + "main/").encode(), f"{KIT_DOCS}v{__version__}/".encode()
        )
    return data


def append_missing_lines(original: bytes, proposed: bytes) -> bytes:
    """Keep an existing rules file; add only the proposed rule lines it lacks."""
    present = set(original.decode("utf-8").splitlines())
    lines = proposed.decode("utf-8").splitlines()
    missing = [s for s in lines if s and not s.startswith("#") and s not in present]
    if not missing:
        return original
    header = next((s for s in lines if s.startswith("#")), "# Orca agent workflow")
    data = original + (b"\n" if original and not original.endswith(b"\n") else b"")
    return data + ("\n" + header + "\n" + "\n".join(missing) + "\n").encode()


def safe_path(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or "\\" in name:
        raise ValueError("Managed paths must be relative POSIX paths")
    if Path(name).is_absolute() or any(p in ("", ".", "..") for p in name.split("/")):
        raise ValueError("Managed paths cannot be absolute or contain traversal")
    path = root / name
    current = path
    while current != root:
        if current.is_symlink():
            raise ValueError(f"Refusing symlink: {current}")
        if current != path and current.exists() and not current.is_dir():
            raise ValueError(f"Managed parent is not a folder: {name}")
        current = current.parent
    if not path.resolve().is_relative_to(root):
        raise ValueError("Managed path escapes the project")
    return path


def plan(target: Path, args: argparse.Namespace, config: bytes | None = None) -> list[dict]:
    """Every managed file's action; `config` supplies a new project's workflow.json."""
    minimal = bool(getattr(args, "minimal", False))
    opencode = bool(getattr(args, "opencode", False))
    pre_push_hook = bool(getattr(args, "pre_push_hook", False))
    vendor = bool(getattr(args, "vendor", False))
    if minimal:
        incompatible = [
            flag
            for flag, on in (
                ("--vendor", vendor),
                ("--opencode", opencode),
                ("--pre-push-hook", pre_push_hook),
            )
            if on
        ]
        if incompatible:
            raise ValueError(
                f"--minimal cannot be combined with {', '.join(incompatible)}; "
                "minimal mode only manages .agents/workflow.json, AGENTS.md, and .gitignore"
            )
        entries: list[tuple[str, Path | None]] = [(name, None) for name in MINIMAL_PATHS]
    else:
        optional = tuple(
            g for g, on in (("opencode", opencode), ("pre-push-hook", pre_push_hook)) if on
        )
        files = template_files(optional)
        if vendor:
            files.update(runtime_files())
        entries = list(files.items())
    operations = []
    for relative, source in entries:
        path = safe_path(target, relative)
        if path.exists() and not path.is_file():
            raise ValueError(f"Expected a regular file: {relative}")
        original = path.read_bytes() if path.is_file() else None
        if relative == task_scope.CONFIG:
            if original is not None:
                pinned = task_scope.load_config(original)["runtime"].get("version")
                note = "unchanged" if pinned == __version__ else f"keep (pins {pinned})"
                operations.append({"path": relative, "action": note, "data": original})
                continue
            data = config if config is not None else render_config(target, args)
        elif minimal and relative == "AGENTS.md":
            data = render_minimal_agents_md()
        elif minimal and relative == ".gitignore":
            data = MINIMAL_GITIGNORE
        else:
            assert source is not None
            data = proposed(relative, source)
        if original == data:
            action = "unchanged"
        elif original is None:
            action = "create"
        elif relative in RULE_FILES:
            data = append_missing_lines(original, data)
            action = "unchanged" if data == original else "append-rules"
        else:
            action = "merge"
        operations.append(
            {
                "path": relative,
                "action": action,
                "data": data,
                "original": original,
                "executable": relative in EXECUTABLE,
            }
        )
    return operations


def open_flags(path: Path, flags: int) -> int:
    # Windows has no O_NOFOLLOW and opens descriptors in text mode by default.
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and path.is_symlink():
        raise ValueError(f"Refusing to write through a symlink: {path}")
    return flags | nofollow | getattr(os, "O_BINARY", 0)


def write(path: Path, data: bytes, executable: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        path, open_flags(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 0o755 if executable else 0o644
    )
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)


def apply(target: Path, operations: list[dict]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for operation in operations:
        path = safe_path(target, operation["path"])
        if operation["action"] == "create":
            write(path, operation["data"], operation["executable"])
        elif operation["action"] == "append-rules":
            if path.read_bytes() != operation["original"]:
                raise ValueError(f"File changed after preflight: {path}")
            extra = operation["data"][len(operation["original"]) :]
            descriptor = os.open(path, open_flags(path, os.O_WRONLY | os.O_APPEND))
            with os.fdopen(descriptor, "wb") as output:
                output.write(extra)
        elif operation["action"] == "merge":
            # The custom file stays; the candidate sits beside it for a semantic merge.
            candidate = safe_path(target, f"{MERGE_FOLDER}/{operation['path']}")
            if candidate.exists():
                candidate.unlink()
            write(candidate, operation["data"], False)


def main() -> int:
    parser = argparse.ArgumentParser(prog="orca-agent-workflow init", description=__doc__)
    parser.add_argument("--target", type=Path, default=Path("."), help="Project folder")
    parser.add_argument("--apply", action="store_true", help="Write; without it, only preview")
    parser.add_argument("--name")
    parser.add_argument("--repository", help="Repository owner/name (default: origin)")
    parser.add_argument("--stack", choices=("python", "node", "other"))
    parser.add_argument("--check", action="append", help="Verification command; repeatable")
    parser.add_argument("--coordinator", choices=providers.coordinator_agents())
    parser.add_argument(
        "--antigravity-planner", metavar="MODEL",
        help="Enable an exact Gemini 4 Neon model for planning through Antigravity",
    )
    parser.add_argument("--opencode", action="store_true", help="Also install OpenCode commands")
    parser.add_argument(
        "--pre-push-hook", action="store_true", help="Also install the protected-branch hook"
    )
    parser.add_argument(
        "--vendor", action="store_true", help="Copy the runtime into .agents/runtime/"
    )
    parser.add_argument(
        "--minimal",
        action="store_true",
        help="Install minimal footprint (.agents/workflow.json, AGENTS.md, .gitignore) for per-user plugin skills",
    )
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 11):
            raise ValueError("Python 3.11 or newer is required")
        if args.target.is_symlink():
            raise ValueError("The target itself cannot be a symlink")
        target = args.target.expanduser().resolve()
        if target.exists() and not target.is_dir():
            raise ValueError("Target must be a directory")
        antigravity_model = args.antigravity_planner
        if antigravity_model is not None and not providers.exact_model(
            "antigravity", antigravity_model, role="planner"
        ):
            raise ValueError("Choose an exact Antigravity Gemini 4 Neon model ID from agy models.")
        operations = plan(target, args)
        if args.apply:
            apply(target, operations)
        merges = [op["path"] for op in operations if op["action"] == "merge"]
        config_bytes = next((op["data"] for op in operations if op["path"] == task_scope.CONFIG), None)
        if config_bytes is None:
            raise ValueError(f"Install plan did not produce {task_scope.CONFIG}")
        config = task_scope.load_config(config_bytes)
        if args.minimal:
            next_step = (
                (
                    f"Review and commit the files, merge the listed ones by hand (candidates in "
                    f"{MERGE_FOLDER}/), install workflow skills per user (see plugin_hints), "
                    f"then run: uvx orca-agent-workflow@{__version__} check"
                    if merges
                    else "Review and commit the files, install workflow skills per user "
                    f"(see plugin_hints), then run: uvx orca-agent-workflow@{__version__} check"
                )
                if args.apply
                else "Nothing written. Re-run with --minimal --apply to install."
            )
        else:
            next_step = (
                "Review and commit the files, merge the listed ones by hand (candidates in "
                f"{MERGE_FOLDER}/), then run: python3 .agents/workflow.py check"
                if args.apply
                else "Nothing written. Re-run with --apply to install."
            )
        report = {
            "target": str(target),
            "version": __version__,
            "applied": args.apply,
            "project": config["project"],
            "current_revisions": adoption.revisions(target),
            "files": [{"path": op["path"], "action": op["action"]} for op in operations],
            "requires_merge": merges,
            "executable": [op["path"] for op in operations if op.get("executable")],
            "next": next_step,
        }
        if args.minimal:
            report["install_mode"] = "minimal"
            report["plugin_hints"] = PLUGIN_HINTS
        if antigravity_model is not None:
            planners = review_gate.enabled_profiles(task_scope.roles_policy(config), "planner")
            enabled = any(
                profile["agent"] == "antigravity" and profile["model"] == antigravity_model
                for profile in planners
            )
            report["antigravity_planner"] = {"model": antigravity_model, "enabled": enabled}
            if not enabled:
                report["antigravity_planner"]["next"] = (
                    "Existing configuration kept. Add the requested profile to roles.planner "
                    "in .agents/workflow.json through a reviewed configuration change."
                )
        if suggestions := native.preview(target):
            report["native_verification"] = suggestions
        if args.apply and os.name == "nt":
            report["windows_executable_bits"] = (
                "Stage the files listed under executable with `git add --chmod=+x -- <paths>`."
            )
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
        message = str(exc) or exc.__class__.__name__
        parser.exit(1, f"init: {message}\n")
    return 0
