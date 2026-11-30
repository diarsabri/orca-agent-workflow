#!/usr/bin/env python3
"""Cross-platform read-only Gemini CLI reviewer: qualification probe and confined runs.

``qualify`` verifies the installed Gemini CLI binary outside the checkout (refusing
Windows ``.cmd``/``.bat`` shims), checks required non-interactive JSON/model/prompt
flags, validates isolated read-only settings loading, and binds the qualification
receipt to the binary, settings profile, and adapter digests. ``run`` refuses unless
a passing qualification matches the current binary, profile, and adapter, then
reviews frozen copies of exactly the inputs listed by a reviewer manifest.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from orca_agent_workflow import providers, task_scope

CACHE = Path.home() / ".cache/orca-agent-workflow/gemini-review"
QUALIFICATION = Path(".tmp/agent-qualification/gemini-reviewer.json")
DEFAULT_MODEL = "gemini-2.5-pro"
DEFAULT_TIMEOUT = 900
PROBE_TIMEOUT = 30

# Tools explicitly denied in the locked-down Gemini settings policy.
EXCLUDED_TOOLS: tuple[str, ...] = (
    "run_shell_command",
    "write_file",
    "replace",
    "edit",
    "delete_file",
    "save_memory",
    "web_fetch",
    "google_web_search",
)


def readonly_settings() -> dict[str, Any]:
    """Locked-down Gemini CLI settings disallowing core, write, shell, web, and MCP tools."""
    return {
        "tools": {
            "core": [],
            "exclude": list(EXCLUDED_TOOLS),
        },
        "mcpServers": {},
    }


def _readonly_settings_bytes() -> bytes:
    return (json.dumps(readonly_settings(), indent=2, sort_keys=True) + "\n").encode("utf-8")


def profile_digest() -> str:
    """Binds a qualification receipt to the exact locked-down read-only settings policy."""
    return task_scope.sha(_readonly_settings_bytes())


def _write_readonly_settings(config_home: Path) -> Path:
    settings_path = config_home / ".gemini" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_bytes(_readonly_settings_bytes())
    return settings_path


def _isolated_env(config_home: Path, settings_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GEMINI_CLI_HOME"] = str(config_home)
    env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(settings_path)
    env["NO_COLOR"] = "1"
    return env


def _try_project_root() -> Path | None:
    try:
        return task_scope.project_root()
    except (ValueError, OSError):
        return None


def gemini_binary(root: Path | None = None) -> Path:
    """Resolve the native Gemini CLI executable outside the checkout."""
    adapter = providers.get_provider("gemini")
    if adapter is None:
        raise ValueError("Gemini provider adapter is not registered")
    try:
        found = adapter.resolve_executable(root)
    except FileNotFoundError as exc:
        raise ValueError("Gemini CLI is not installed") from exc
    return Path(found).resolve(strict=True)


def _review_changes(review: Path, inputs: dict[str, str]) -> list[str]:
    """Detect modified, deleted, replaced, or newly created paths in the frozen review folder."""
    changed: list[str] = []
    for path, expected in sorted(inputs.items()):
        target = review / path
        if target.is_symlink() or not target.is_file():
            changed.append(path)
            continue
        try:
            if task_scope.digest(target) != expected:
                changed.append(path)
        except OSError:
            changed.append(path)
    expected_paths = set(inputs)
    expected_dirs: set[str] = set()
    for path in expected_paths:
        parts = path.split("/")
        for index in range(1, len(parts)):
            expected_dirs.add("/".join(parts[:index]))
    for entry in sorted(review.rglob("*")):
        rel = entry.relative_to(review).as_posix()
        if entry.is_dir() and not entry.is_symlink():
            if rel not in expected_dirs and rel not in changed:
                changed.append(rel)
            continue
        if rel not in expected_paths and rel not in changed:
            changed.append(rel)
    return changed


def _run_probe(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None


def qualify(checkout: Path | None = None, *, timeout: int = PROBE_TIMEOUT) -> dict[str, Any]:
    """Probe the Gemini CLI binary, required flags, and isolated read-only config loading."""
    if timeout <= 0:
        raise ValueError("Qualification timeout must be positive")
    binary = gemini_binary(checkout)
    CACHE.mkdir(parents=True, exist_ok=True)
    frozen_dir = Path(tempfile.mkdtemp(prefix="qual-frozen-", dir=CACHE)).resolve()
    config_home = Path(tempfile.mkdtemp(prefix="qual-cfg-", dir=CACHE)).resolve()
    results: dict[str, bool] = {
        "version_ok": False,
        "help_ok": False,
        "supports_output_format": False,
        "supports_prompt_flag": False,
        "supports_model_flag": False,
        "readonly_config_isolated": False,
    }
    version = ""
    try:
        settings_path = _write_readonly_settings(config_home)
        sample_bytes = b"REVIEW-INPUT\n"
        (frozen_dir / "in.txt").write_bytes(sample_bytes)
        inputs = {"in.txt": task_scope.sha(sample_bytes)}
        env = _isolated_env(config_home, settings_path)

        ver_res = _run_probe([str(binary), "--version"], cwd=frozen_dir, env=env, timeout=timeout)
        if ver_res is not None and ver_res.returncode == 0:
            version = (ver_res.stdout or "").strip()
            results["version_ok"] = bool(version)

        help_res = _run_probe([str(binary), "--help"], cwd=frozen_dir, env=env, timeout=timeout)
        if help_res is not None and help_res.returncode == 0:
            help_text = (help_res.stdout or "") + "\n" + (help_res.stderr or "")
            results["help_ok"] = True
            results["supports_output_format"] = "--output-format" in help_text
            results["supports_prompt_flag"] = "-p" in help_text or "--prompt" in help_text
            results["supports_model_flag"] = "--model" in help_text or "-m" in help_text

        changed = _review_changes(frozen_dir, inputs)
        settings_intact = (
            settings_path.is_file() and task_scope.digest(settings_path) == profile_digest()
        )
        results["readonly_config_isolated"] = (
            results["version_ok"] and settings_intact and changed == []
        )
    finally:
        shutil.rmtree(frozen_dir, ignore_errors=True)
        shutil.rmtree(config_home, ignore_errors=True)

    return {
        "version": 1,
        "agent": "gemini",
        "role": "reviewer",
        "passed": all(results.values()),
        "results": results,
        "gemini_path": str(binary),
        "binary_sha256": task_scope.digest(binary),
        "gemini_version": version,
        "profile_sha256": profile_digest(),
        "adapter_sha256": task_scope.digest(Path(__file__).resolve()),
        "checked_at": time.time(),
    }


def _extract_session_metadata(
    raw_stdout: str,
) -> tuple[str | None, str, set[str], dict[str, Any] | None]:
    """Parse Gemini CLI ``--output-format json`` output for session ID, response, and models."""
    if not raw_stdout.strip():
        return None, "", set(), None
    try:
        payload = json.loads(raw_stdout)
    except ValueError:
        return None, "", set(), None
    if not isinstance(payload, dict):
        return None, "", set(), None

    raw_sid = payload.get("session_id")
    if not isinstance(raw_sid, str) or not raw_sid.strip():
        raw_sid = payload.get("sessionId")
    session_id = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None

    response_text = ""
    for key in ("response", "text", "output"):
        value = payload.get(key)
        if isinstance(value, str):
            response_text = value
            break

    models: set[str] = set()
    stats = payload.get("stats")
    if isinstance(stats, dict):
        stats_models = stats.get("models")
        if isinstance(stats_models, dict):
            for name in stats_models:
                if isinstance(name, str) and name.strip():
                    models.add(name.strip())
    raw_session_models = payload.get("session_models")
    if isinstance(raw_session_models, list):
        for name in raw_session_models:
            if isinstance(name, str) and name.strip():
                models.add(name.strip())
    for key in ("model", "effective_model"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            models.add(value.strip())

    return session_id, response_text, models, payload


def _safe_write_stdin(stream: Any, prompt: str) -> None:
    """Write and close child stdin, tolerating early child exit on POSIX and Windows."""
    try:
        stream.write(prompt)
    except BrokenPipeError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.EPIPE, errno.EINVAL):
            raise
    try:
        stream.close()
    except BrokenPipeError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.EPIPE, errno.EINVAL):
            raise


def run(
    manifest: Path,
    brief: Path,
    out: Path,
    qualification: Path,
    model: str,
    *,
    policy: Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    base_sha: str | None = None,
    dispatch_id: str | None = None,
) -> dict[str, Any]:
    """Run a confined read-only Gemini CLI review against frozen manifest inputs."""
    if timeout <= 0:
        raise ValueError("Gemini review timeout must be a positive integer")
    manifest, brief, out, qualification = (
        Path(path).resolve() for path in (manifest, brief, out, qualification)
    )
    policy = Path(policy).resolve() if policy else None

    if not providers.exact_model("gemini", model, role="reviewer"):
        raise ValueError("Gemini reviewer requires an exact model ID")

    binary = gemini_binary(_try_project_root())
    current_binary_sha = task_scope.digest(binary)
    current_adapter_sha = task_scope.digest(Path(__file__).resolve())
    current_profile_sha = profile_digest()

    qual = json.loads(qualification.read_text(encoding="utf-8"))
    if (
        not isinstance(qual, dict)
        or qual.get("passed") is not True
        or qual.get("binary_sha256") != current_binary_sha
        or qual.get("adapter_sha256") != current_adapter_sha
        or qual.get("profile_sha256") != current_profile_sha
    ):
        raise ValueError(
            "No passing qualification for this Gemini binary, profile and adapter; run qualify"
        )

    config = task_scope.load_config(policy.read_bytes()) if policy else None
    scope = None
    if config is None:
        scope = task_scope.Scope(manifest)
        _, config = task_scope.base_config(scope.root, scope.data["policy_base"])
    if not task_scope.enabled_profile(task_scope.roles_policy(config), "reviewer", "gemini", model):
        raise ValueError("Gemini reviewer profile is not enabled in the trusted policy")
    scope = scope or task_scope.Scope(manifest)
    if scope.data["role"] != "reviewer":
        raise ValueError("A reviewer manifest is required")
    if binary.is_relative_to(scope.root.resolve()):
        raise ValueError("Refusing to run a checkout-local Gemini binary")

    out.mkdir(parents=True, exist_ok=False)
    CACHE.mkdir(parents=True, exist_ok=True)
    frozen_dir = Path(tempfile.mkdtemp(prefix=scope.data["head"][:12] + "-", dir=CACHE)).resolve()
    config_home = Path(tempfile.mkdtemp(prefix="gemini-cfg-", dir=CACHE)).resolve()
    inputs: dict[str, str] = {}
    ended: str | None = None
    timed_out = False
    returncode = -1
    argv = [
        str(binary),
        "--model",
        model,
        "--output-format",
        "json",
        "-p",
        "",
    ]

    try:
        for path in sorted(scope.read):
            if path.startswith(".tmp/"):
                with os.fdopen(scope.open_file(path), "rb") as handle:
                    data = handle.read()
            else:
                data = task_scope.git_bytes(
                    scope.root, "cat-file", "blob", scope.data["head"] + ":" + path
                )
            target = frozen_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            inputs[path] = task_scope.sha(data)

        settings_path = _write_readonly_settings(config_home)
        env = _isolated_env(config_home, settings_path)
        prompt = (
            brief.read_text(encoding="utf-8")
            + "\n\nEvery readable path is copied into your current directory under the same"
            " relative path. Stay strictly read-only and do not modify files or run commands."
            " Reply with only the complete review report.\n"
        )

        session_path = out / "session.json"
        stderr_path = out / "stderr.log"
        deadline = time.monotonic() + timeout
        with (
            session_path.open("w", encoding="utf-8", newline="\n") as stdout_file,
            stderr_path.open("w", encoding="utf-8", newline="\n") as stderr_file,
        ):
            process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
                cwd=frozen_dir,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                assert process.stdin is not None
                _safe_write_stdin(process.stdin, prompt)
                while process.poll() is None:
                    try:
                        scope.live()
                    except task_scope.ScopeEnded as exc:
                        ended = str(exc)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    time.sleep(0.1)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            returncode = process.wait()
        changed = _review_changes(frozen_dir, inputs)
    finally:
        shutil.rmtree(frozen_dir, ignore_errors=True)
        shutil.rmtree(config_home, ignore_errors=True)

    raw_stdout = (out / "session.json").read_text(encoding="utf-8", errors="replace")
    session_id, response_text, models, _ = _extract_session_metadata(raw_stdout)
    report_written = False
    if response_text.strip():
        (out / "report.md").write_text(response_text, encoding="utf-8", newline="\n")
        report_written = True

    if models == {model}:
        effective_model: str | None = model
    elif len(models) == 1:
        effective_model = next(iter(models))
    else:
        effective_model = None

    resolved_base_sha = base_sha if base_sha is not None else scope.data.get("policy_base")
    resolved_dispatch_id = dispatch_id or f"dispatch-gemini-{uuid.uuid4().hex[:16]}"
    adapter = providers.get_provider("gemini")
    ok = (
        not ended
        and not timed_out
        and returncode == 0
        and not changed
        and report_written
        and models == {model}
        and bool(session_id)
    )
    if ok:
        status = "completed"
    elif timed_out:
        status = "timeout"
    elif ended:
        status = "grant_ended"
    else:
        status = "failed"

    receipt: dict[str, Any] = {
        "version": 1,
        "agent": adapter.name if adapter else "gemini",
        "role": "reviewer",
        "model": model,
        "requested_model": model,
        "effective_model": effective_model,
        "session_models": sorted(models),
        "model_evidence": (adapter.model_evidence if adapter else None)
        or "gemini-session-metadata",
        "qualification_sha256": task_scope.digest(qualification),
        "binary_sha256": current_binary_sha,
        "adapter_sha256": current_adapter_sha,
        "gemini_version": qual.get("gemini_version", ""),
        "manifest_sha256": scope.sha,
        "head_sha": scope.data["head"],
        "base_sha": resolved_base_sha,
        "session_id": session_id,
        "dispatch_id": resolved_dispatch_id,
        "grant_ended": ended,
        "inputs": inputs,
        "inputs_changed": changed,
        "returncode": returncode,
        "ok": ok,
        "status": status,
        "argv": argv,
    }
    task_scope.atomic_json(out / "launch.json", receipt)

    if timed_out:
        raise ValueError(f"Gemini review timed out after {timeout}s; see launch.json")
    if ended or returncode or changed or not report_written:
        raise ValueError("Gemini review did not complete cleanly; see session.json and launch.json")
    if models != {model}:
        raise ValueError("Gemini session did not record exactly the requested model")
    if not session_id:
        raise ValueError("Gemini session did not record a session_id")
    scope.live()
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["qualify", "run"])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--brief", type=Path)
    parser.add_argument(
        "--policy",
        type=Path,
        help="A saved copy of the base's .agents/workflow.json; default: the manifest's policy_base",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--out",
        type=Path,
        help="Output file path (for qualify) or output directory (for run)",
    )
    parser.add_argument("--qualification", type=Path, default=QUALIFICATION)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)
    try:
        if args.action == "qualify":
            record = qualify(_try_project_root())
            destination = args.out if args.out is not None else args.qualification
            destination.parent.mkdir(parents=True, exist_ok=True)
            task_scope.atomic_json(destination, record)
            print(json.dumps(record, indent=2))
            return 0 if record["passed"] else 1
        if not (args.manifest and args.brief and args.out):
            parser.error("run needs --manifest, --brief and --out")
        receipt = run(
            args.manifest,
            args.brief,
            args.out,
            args.qualification,
            args.model,
            policy=args.policy,
            timeout=args.timeout,
        )
        print(json.dumps(receipt))
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"gemini-review: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
