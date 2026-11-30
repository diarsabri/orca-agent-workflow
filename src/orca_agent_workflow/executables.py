"""Safe Windows/POSIX executable resolution outside the checkout without batch shims."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

WINDOWS = os.name == "nt"
BATCH_SUFFIXES = (".cmd", ".bat")
_BATCH_CANDIDATE_SUFFIXES = (
    ".cmd",
    ".bat",
    ".CMD",
    ".BAT",
    ".cmd.",
    ".bat.",
    ".cmd ",
    ".bat ",
)


def _is_windows(windows: bool | None = None) -> bool:
    return WINDOWS if windows is None else windows


def reject_batch_launcher(
    executable: str, name: str | None = None, *, windows: bool | None = None
) -> str:
    """Refuse Windows .cmd/.bat launchers, including trailing-dot/space variants.

    cmd.exe re-parses batch arguments, so user or worker text could execute commands.
    Windows strips trailing dots and spaces from path components before dispatch.
    """
    if _is_windows(windows):
        basename = PureWindowsPath(executable).name
        cleaned = basename.rstrip(". ").casefold()
        if cleaned.endswith(BATCH_SUFFIXES):
            if name:
                raise ValueError(
                    f"{executable} is a batch launcher; install or put native {name}.exe first on PATH"
                )
            raise ValueError(
                f"{executable} is a batch launcher; put a native .exe executable first on PATH"
            )
    return executable


def host_executable(
    name: str,
    root: Path | None = None,
    suffixes: tuple[str, ...] | None = None,
    *,
    windows: bool | None = None,
    reject_batch: bool = True,
) -> str:
    """Resolve an absolute executable from absolute PATH entries outside the checkout.

    Never searches the current working directory or relative PATH entries, and on
    Windows refuses .cmd/.bat shims encountered ahead of native .exe executables.
    """
    is_windows = _is_windows(windows)
    if is_windows and reject_batch:
        reject_batch_launcher(name, windows=True)
    resolved_root = root.resolve() if root is not None else None
    search_suffixes = ((".exe",) if is_windows else ("",)) if suffixes is None else suffixes
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip('"')
        if not cleaned:
            continue
        folder = Path(cleaned)
        if not folder.is_absolute():
            continue
        for suffix in search_suffixes:
            candidate = folder / (name + suffix)
            try:
                if not candidate.is_file():
                    continue
                if not is_windows and not os.access(candidate, os.X_OK):
                    continue
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved_root is not None and resolved.is_relative_to(resolved_root):
                continue
            if is_windows and reject_batch:
                reject_batch_launcher(str(resolved), name, windows=True)
            return str(resolved)
        if is_windows and reject_batch:
            for batch_suffix in _BATCH_CANDIDATE_SUFFIXES:
                candidate = folder / (name + batch_suffix)
                try:
                    if not candidate.is_file():
                        continue
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if resolved_root is not None and resolved.is_relative_to(resolved_root):
                    continue
                reject_batch_launcher(str(resolved), name, windows=True)
    raise FileNotFoundError(f"{name} was not found on PATH outside the checkout")


def git_executable(root: Path | None = None, *, windows: bool | None = None) -> str:
    """Absolute Git from safe PATH entries outside the checkout; never CWD or checkout."""
    is_windows = _is_windows(windows)
    try:
        return host_executable("git", root, windows=is_windows)
    except FileNotFoundError:
        if is_windows:
            raise FileNotFoundError("git.exe was not found on PATH; install Git for Windows")
        raise FileNotFoundError("git was not found on PATH outside the checkout")


def claude_executable(root: Path | None = None, *, windows: bool | None = None) -> str:
    """Absolute native Claude CLI outside the checkout; refuses Windows batch shims."""
    is_windows = _is_windows(windows)
    try:
        return host_executable(
            "claude",
            root,
            (".exe",) if is_windows else ("",),
            windows=is_windows,
            reject_batch=True,
        )
    except FileNotFoundError:
        if is_windows:
            raise FileNotFoundError(
                "claude.exe was not found on PATH; install native claude.exe"
            )
        raise FileNotFoundError("claude was not found on PATH outside the checkout")


def orca_executable(root: Path | None = None, *, windows: bool | None = None) -> str:
    """Absolute native Orca CLI outside the checkout; refuses Windows batch launchers."""
    is_windows = _is_windows(windows)
    configured = os.environ.get("ORCA_CLI")
    if configured:
        if is_windows:
            reject_batch_launcher(configured, "orca", windows=True)
            path = PureWindowsPath(configured)
            # Compare the whole name: older Pythons report no suffix for "orca.cmd.", and
            # Windows drops trailing dots/spaces before dispatching the file.
            if not path.is_absolute() or path.name.casefold() != "orca.exe":
                raise ValueError(
                    f"{configured} is not a native orca.exe; put it first on PATH"
                )
        return configured
    try:
        return host_executable(
            "orca",
            root,
            (".exe",) if is_windows else ("",),
            windows=is_windows,
            reject_batch=True,
        )
    except FileNotFoundError:
        if is_windows:
            raise FileNotFoundError("orca.exe was not found on PATH; install native orca.exe")
        raise FileNotFoundError("orca was not found on PATH outside the checkout")
