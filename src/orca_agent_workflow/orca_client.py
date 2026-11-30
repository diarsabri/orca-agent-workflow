"""Shared Orca CLI JSON RPC helper with bounded error diagnostics."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from orca_agent_workflow import executables

DEFAULT_TIMEOUT = 60.0
MAX_ERROR_SNIPPET = 300


def format_non_json_error(result: subprocess.CompletedProcess[str]) -> str:
    """Format a bounded diagnostic message when Orca does not return valid JSON."""
    details = []
    stderr = (result.stderr or "").strip()
    stdout = (result.stdout or "").strip()
    if stderr:
        details.append(f"stderr={stderr[:MAX_ERROR_SNIPPET]!r}")
    if stdout:
        details.append(f"stdout={stdout[:MAX_ERROR_SNIPPET]!r}")
    suffix = f" (rc={result.returncode}" + (f", {', '.join(details)}" if details else "") + ")"
    return f"Orca did not return a JSON receipt{suffix}."


def _invoke_orca(
    args: Sequence[str],
    *,
    root: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    local_only: bool = False,
    cli: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    if isinstance(args, (str, bytes)):
        raise TypeError("args must be a sequence of CLI arguments, not a string")
    executable = executables.orca_executable(root) if cli is None else cli
    argv = [executable, *args]
    if local_only:
        argv.extend(["--environment", "local"])
    argv.append("--json")
    run_fn = subprocess.run if runner is None else runner
    result = run_fn(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError(format_non_json_error(result)) from exc
    if not isinstance(data, dict):
        raise ValueError("Orca returned an invalid receipt shape")
    return result, data


def run_orca(
    args: Sequence[str],
    *,
    root: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    local_only: bool = False,
    cli: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke the Orca CLI with `--json` and return `(returncode, receipt_dict)`."""
    result, data = _invoke_orca(
        args,
        root=root,
        timeout=timeout,
        local_only=local_only,
        cli=cli,
        runner=runner,
    )
    return result.returncode, data


def orca_json(
    args: Sequence[str],
    *,
    root: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    local_only: bool = False,
    cli: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Invoke Orca with `--json`, require `ok: true` and a dict `result`, and return it."""
    result, data = _invoke_orca(
        args,
        root=root,
        timeout=timeout,
        local_only=local_only,
        cli=cli,
        runner=runner,
    )
    if result.returncode or data.get("ok") is not True:
        error = data.get("error")
        detail = (
            str(error)
            if error is not None
            else (result.stderr or "").strip()[:MAX_ERROR_SNIPPET]
        )
        raise ValueError(f"Orca operation failed: {detail}")
    payload = data.get("result")
    if not isinstance(payload, dict):
        raise ValueError("Orca returned an invalid result shape")
    return payload
