#!/usr/bin/env python3
"""Run this project's pinned orca-agent-workflow runtime. Python 3.11+.

Usage: python3 .agents/workflow.py <command> [options]   (commands: --help)

The runtime is the folder named by ORCA_AGENT_WORKFLOW_RUNTIME, else the vendored
copy in .agents/runtime/ when present, otherwise
`uvx orca-agent-workflow@<version>` with the version pinned in .agents/workflow.json.
This launcher runs from the current checkout: for trusted steps (the review gate),
run the version pinned by the reviewed base, as the review-pr skill describes.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

AGENTS = Path(__file__).resolve().parent
ROOT = AGENTS.parent

# CLI flags whose values are caller-relative filesystem paths (not checkout-relative specs).
PATH_OPTIONS = {
    "init": frozenset({"--target"}),
    "migrate": frozenset({"--target"}),
    "scope": frozenset({"--manifest", "--bundle", "--policy"}),
    "resume-dispatch": frozenset({"--bundle", "--brief"}),
    "review-gate": frozenset(
        {"--policy", "--record", "--launch-receipt", "--review-report", "--sensitive-paths"}
    ),
    "codex-review": frozenset({"--manifest", "--brief", "--policy", "--out", "--qualification"}),
}


def runtime_folder():
    # A runtime folder chosen in the user's own environment (development, CI, tests).
    chosen = os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME")
    if chosen:
        return Path(chosen)
    vendored = AGENTS / "runtime"
    if (vendored / "orca_agent_workflow" / "__init__.py").is_file():
        return vendored
    # The kit's own repository runs itself from source.
    pyproject = ROOT / "pyproject.toml"
    source = ROOT / "src"
    if (source / "orca_agent_workflow" / "__init__.py").is_file() and pyproject.is_file():
        if 'name = "orca-agent-workflow"' in pyproject.read_text(encoding="utf-8"):
            return source
    return None


def find_uvx():
    """uvx from absolute PATH entries outside this checkout; Windows would search here first."""
    names = ("uvx.exe",) if os.name == "nt" else ("uvx",)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip('"')
        if not cleaned:
            continue
        folder = Path(cleaned)
        if not folder.is_absolute():
            continue
        for name in names:
            candidate = folder / name
            try:
                if not candidate.is_file():
                    continue
                if os.name != "nt" and not os.access(candidate, os.X_OK):
                    continue
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(ROOT):
                return str(resolved)
    return None


def resolve_relative_path(value, cwd):
    """Resolve a caller-relative path string against cwd without dereferencing symlinks."""
    if not value or value == "-" or value.startswith("~") or Path(value).is_absolute():
        return value
    return os.path.abspath(os.path.join(str(cwd), value))


def resolve_path_args(argv, cwd):
    """Anchor relative filesystem path flags to the caller's cwd before changing to ROOT."""
    if not argv:
        return list(argv)
    options = PATH_OPTIONS.get(argv[0])
    if not options:
        return list(argv)
    result = [argv[0]]
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            result.extend(argv[index:])
            break
        if arg in options:
            result.append(arg)
            if index + 1 < len(argv):
                result.append(resolve_relative_path(argv[index + 1], cwd))
                index += 2
            else:
                index += 1
            continue
        option, sep, value = arg.partition("=")
        if sep and option in options:
            result.append(f"{option}={resolve_relative_path(value, cwd)}")
            index += 1
            continue
        result.append(arg)
        index += 1
    return result


def main():
    caller_cwd = Path.cwd().resolve()
    argv = resolve_path_args(sys.argv[1:], caller_cwd)
    folder = runtime_folder()
    folder = folder.resolve() if folder is not None else None
    # Commands act on this project, and its documented paths are relative to the root.
    os.chdir(ROOT)
    if folder is not None:
        sys.path.insert(0, str(folder))
        from orca_agent_workflow.cli import main as run

        return run(argv)
    try:
        pin = json.loads((AGENTS / "workflow.json").read_text(encoding="utf-8"))["runtime"]
        version = pin["version"]
    except (OSError, ValueError, KeyError, TypeError):
        print("workflow: .agents/workflow.json has no runtime version pin", file=sys.stderr)
        return 1
    uvx = find_uvx()
    if uvx is None:
        print(
            "workflow: install uv (https://docs.astral.sh/uv/) or vendor the runtime with "
            f"`uvx orca-agent-workflow@{version} init --vendor --apply`",
            file=sys.stderr,
        )
        return 1
    return subprocess.call([uvx, f"orca-agent-workflow@{version}", *argv])


if __name__ == "__main__":
    raise SystemExit(main())
