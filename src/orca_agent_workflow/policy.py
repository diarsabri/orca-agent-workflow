"""Shared workflow configuration, trust-anchor, and sensitive-path policy helpers."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from orca_agent_workflow import executables

CONFIG = ".agents/workflow.json"
SENSITIVE_FILE = Path(__file__).resolve().with_name("sensitive.json")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


def digest_bytes(data: bytes) -> str:
    """Return the hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def digest(path: Path) -> str:
    """Return the hex SHA-256 digest of a file's raw bytes."""
    return digest_bytes(path.read_bytes())


def git_bytes(
    root: Path,
    *args: str,
    git_exec: Callable[[Path | None], str] | None = None,
) -> bytes:
    """Run Git in root with hooks and fsmonitor disabled and return raw stdout."""
    resolve_git = executables.git_executable if git_exec is None else git_exec
    return subprocess.check_output(
        [
            resolve_git(root),
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-C",
            str(root),
            *args,
        ],
        stderr=subprocess.DEVNULL,
    )


def git_show(root: Path, ref: str, relative_path: str) -> bytes:
    """Read a file's raw bytes as committed at ref, never from the working tree."""
    return git_bytes(root, "show", f"{ref}:{relative_path}")


def project_root(
    folder: Path | None = None,
    *,
    git_exec: Callable[[Path | None], str] | None = None,
) -> Path:
    """The Git checkout the command runs in; the runtime no longer lives inside it."""
    start = (folder or Path.cwd()).resolve()
    resolve_git = executables.git_executable if git_exec is None else git_exec
    output = subprocess.run(
        [resolve_git(start), "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if output.returncode:
        raise ValueError("Run this command inside the project's Git checkout")
    return Path(output.stdout.strip()).resolve()


def project_folder() -> Path:
    """The checkout, or the current folder of a project not yet under Git."""
    try:
        return project_root()
    except (ValueError, OSError):
        return Path.cwd().resolve()


def load_config(raw: bytes) -> dict[str, Any]:
    """Parse `.agents/workflow.json`: project, runtime pin, roles, gates and sensitive paths."""
    config = json.loads(raw.decode("utf-8"))
    project = config.get("project") if isinstance(config, dict) else None
    if (
        not isinstance(config, dict)
        or type(config.get("version")) is not int
        or config["version"] != 1
        or not isinstance(project, dict)
        or not isinstance(project.get("repository"), str)
        or not isinstance(config.get("roles"), dict)
        or not isinstance(config.get("runtime"), dict)
    ):
        raise ValueError("Unsupported .agents/workflow.json; expected version 1")
    extra = config.get("sensitive_patterns", [])
    if not isinstance(extra, list) or not all(isinstance(p, str) and p for p in extra):
        raise ValueError("sensitive_patterns must be a list of glob patterns")
    return config


def roles_policy(config: dict[str, Any]) -> dict[str, Any]:
    """The roles view that profile checks and the review gate validate against."""
    return {
        "version": 2,
        "repository": config["project"]["repository"],
        "max_fix_rounds": config.get("max_fix_rounds", 2),
        "reviewer_provider_differs_from_planner": config.get(
            "reviewer_provider_differs_from_planner"
        ),
        "roles": config["roles"],
    }


def try_base_config(
    root: Path,
    ref: str,
    *,
    reader: Callable[[Path, str, str], bytes] | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    """Read `.agents/workflow.json` at a reviewed commit, or return None if absent."""
    if not isinstance(ref, str) or not _FULL_SHA_RE.fullmatch(ref):
        raise ValueError("The trusted policy ref must be a full commit SHA")
    read_blob = git_show if reader is None else reader
    try:
        data = read_blob(root, ref, CONFIG)
    except subprocess.CalledProcessError:
        return None
    return data, load_config(data)


def base_config(
    root: Path,
    ref: str,
    *,
    reader: Callable[[Path, str, str], bytes] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """The configuration as committed at a reviewed ref, never the working tree."""
    if not isinstance(ref, str) or not _FULL_SHA_RE.fullmatch(ref):
        raise ValueError("The trusted policy ref must be a full commit SHA")
    read_blob = git_show if reader is None else reader
    try:
        data = read_blob(root, ref, CONFIG)
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"Cannot read {CONFIG} at the trusted revision {ref}. "
            "Verify that the revision is available locally and contains the reviewed policy. "
            "For default refs after adoption, check workflow.py status from the task checkout."
        ) from exc
    return data, load_config(data)


def sensitive_patterns(
    config: dict[str, Any] | list[str] | tuple[str, ...] | None = None,
    *,
    sensitive_file: Path | None = None,
) -> list[str]:
    """The runtime's default patterns plus optional project patterns from trusted config."""
    path = SENSITIVE_FILE if sensitive_file is None else sensitive_file
    data = json.loads(path.read_text(encoding="utf-8"))
    patterns = data.get("patterns") if isinstance(data, dict) else None
    if (
        not isinstance(patterns, list)
        or not patterns
        or not all(isinstance(p, str) and p for p in patterns)
    ):
        raise ValueError("sensitive.json must hold a non-empty list of glob patterns")
    if config is None:
        extra: list[str] | tuple[str, ...] = ()
    elif isinstance(config, dict):
        raw_extra = config.get("sensitive_patterns", [])
        if not isinstance(raw_extra, list) or not all(
            isinstance(p, str) and p for p in raw_extra
        ):
            raise ValueError("sensitive_patterns must be a list of glob patterns")
        extra = raw_extra
    elif isinstance(config, (list, tuple)):
        if not all(isinstance(p, str) and p for p in config):
            raise ValueError("sensitive_patterns must be a list of glob patterns")
        extra = config
    else:
        raise ValueError("sensitive_patterns expects a config mapping or list of glob patterns")
    return [p.casefold() for p in [*patterns, *extra]]


def is_sensitive(path: str, patterns: list[str] | None = None) -> bool:
    """Gate, build and deploy inputs: allowed only when the approved spec marks them."""
    active_patterns = sensitive_patterns() if patterns is None else patterns
    folded = path.casefold()
    name = folded.rsplit("/", 1)[-1]
    # Patterns with a slash match the whole path; others match only the file name.
    return any(
        fnmatch.fnmatchcase(folded if "/" in pat else name, pat)
        for pat in (p.casefold() for p in active_patterns)
    )


def sensitive_paths(paths: list[str], patterns: list[str] | None = None) -> list[str]:
    """Return paths matching the active sensitive glob patterns, preserving input order."""
    active_patterns = sensitive_patterns() if patterns is None else patterns
    return [path for path in paths if is_sensitive(path, active_patterns)]
