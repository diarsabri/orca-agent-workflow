#!/usr/bin/env python3
"""Inspect local prerequisites. Never launches a model or changes client settings."""

import json
import shutil
import sys

from orca_agent_workflow import check_sync, task_scope


def main() -> int:
    root = task_scope.project_folder()
    executables = {
        name: bool(shutil.which(name)) for name in ("git", "orca", "claude", "codex", "docker")
    }
    problems = check_sync.check(root)
    project: dict = {}
    config_path = root / task_scope.CONFIG
    try:
        project = task_scope.load_config(config_path.read_bytes())["project"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if not problems:
            problems.append(f"Invalid workflow configuration: {exc}")
    checks = project.get("checks")
    checks_configured = (
        isinstance(checks, list)
        and bool(checks)
        and all(isinstance(command, str) and bool(command.strip()) for command in checks)
    )
    record = {
        "python_supported": sys.version_info >= (3, 11),
        "executables": executables,
        "contract_valid": not problems,
        "project_checks_configured": checks_configured,
        "problems": problems,
        "model_calls": 0,
        "note": "Executable presence is not qualification. Review model IDs, run local probes, and prepare the trusted gate image before real dispatch.",
    }
    print(json.dumps(record, indent=2))
    return (
        0 if record["python_supported"] and executables["git"] and record["contract_valid"] else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
