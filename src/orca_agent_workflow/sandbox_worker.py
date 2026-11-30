#!/usr/bin/env python3
"""Run a native coding agent inside a worktree or container sandbox with a scrubbed environment.

Unlike the file-only MCP broker, sandboxed native workers may edit repository files and run
local edit -> test -> lint loops inside an isolated checkout while ambient cloud, database,
CI, and API credential environment variables are stripped. Before launch, the checkout must
be on a clean commit with an approved, committed spec. After completion, the runner records
a structured ``worker-receipt.json`` auditing changed paths, protected workflow controls,
and sensitive files against base-trusted policy.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from orca_agent_workflow import executables, policy, providers, task_plan, task_scope

SUPPORTED_AGENTS = ("claude", "codex")
CONFINEMENTS = ("worktree-sandbox", "docker-sandbox")
DEFAULT_CONFINEMENT = "worktree-sandbox"
DEFAULT_TIMEOUT = 1800
DEFAULT_DOCKER_IMAGE = "orca-sandbox-worker:latest"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")

# Minimal OS, locale, terminal, and local toolchain variables needed so the native CLI
# can run its own login and local test/lint loops without ambient cloud/API credentials.
BASE_ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        # POSIX / general
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        "NO_COLOR",
        "COLORTERM",
        "EDITOR",
        "VISUAL",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        # Local language/package toolchains (paths only, never auth tokens)
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "PYENV_ROOT",
        "NVM_DIR",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "GOPATH",
        "GOMODCACHE",
        "PNPM_HOME",
        "COREPACK_HOME",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        # Windows essentials
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "SYSTEMDRIVE",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
    }
)

# Explicit credential prefixes/names/suffixes stripped unless opted in via --keep-env.
# Enforced as defense-in-depth alongside BASE_ALLOWED_ENV_KEYS.
CREDENTIAL_ENV_EXACT: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "CI_JOB_TOKEN",
        "NPM_TOKEN",
        "PYPI_API_TOKEN",
        "DATABASE_URL",
        "REDIS_URL",
        "PGPASSWORD",
        "MYSQL_PWD",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CLAUDE_API_KEY",
        "CODEX_API_KEY",
        "HF_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }
)
CREDENTIAL_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_CLOUD_",
    "CLOUDSDK_",
    "GITHUB_",
    "SUPABASE_",
    "STRIPE_",
    "FLY_",
    "VERCEL_",
    "NETLIFY_",
    "HEROKU_",
    "CLOUDFLARE_",
    "DIGITALOCEAN_",
    "RAILWAY_",
    "RENDER_",
    "DATABASE_",
    "DB_",
    "POSTGRES_",
    "MONGO_",
    "SENTRY_",
    "DATADOG_",
    "DD_",
    "SLACK_",
    "TWILIO_",
    "SENDGRID_",
    "RESEND_",
    "TWINE_",
    "HUGGINGFACE_",
)
CREDENTIAL_ENV_SUFFIXES: tuple[str, ...] = (
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_API_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_PRIVATE_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
)

DOCKER_SAFE_PASS_KEYS: tuple[str, ...] = ("TERM", "LANG", "LC_ALL", "NO_COLOR", "TZ")


def _git_text(root: Path, *args: str) -> str:
    return task_scope.git_bytes(root, *args).decode("utf-8", errors="replace")


def parse_keep_env(values: Iterable[str] | None) -> tuple[str, ...]:
    """Normalize and validate --keep-env names (supports repeatable and comma-separated args)."""
    if not values:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("Environment variable names must be strings")
        for token in raw.split(","):
            name = token.strip()
            if not name:
                continue
            if not _ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid environment variable name for --keep-env: {name!r}")
            if name not in seen:
                seen.add(name)
                result.append(name)
    return tuple(result)


def is_credential_env_key(key: str) -> bool:
    """True when an environment variable name matches a known credential/secret shape."""
    upper = key.upper()
    return (
        upper in CREDENTIAL_ENV_EXACT
        or upper.startswith(CREDENTIAL_ENV_PREFIXES)
        or upper.endswith(CREDENTIAL_ENV_SUFFIXES)
    )


def scrub_environment(
    source_env: Mapping[str, str] | None = None,
    keep_env: Iterable[str] = (),
) -> tuple[dict[str, str], list[str]]:
    """Build a minimal scrubbed worker environment and return (clean_env, scrubbed_keys).

    Ambient cloud, database, CI, and API credential variables are stripped unless
    explicitly opted in via ``keep_env``. Only minimal OS/PATH/HOME/toolchain variables
    and explicitly allowed ``keep_env`` variables are preserved.
    """
    env = dict(os.environ) if source_env is None else dict(source_env)
    keep_names = parse_keep_env(keep_env)
    keep_upper = {name.upper() for name in keep_names}

    clean: dict[str, str] = {}
    scrubbed: list[str] = []
    for key, value in env.items():
        upper = key.upper()
        if upper in keep_upper:
            clean[key] = value
        elif upper in BASE_ALLOWED_ENV_KEYS and not is_credential_env_key(key):
            clean[key] = value
        else:
            scrubbed.append(key)
    scrubbed.sort()
    return clean, scrubbed


def validate_agent_and_model(agent: str, model: str) -> providers.ProviderAdapter:
    """Validate that agent is supported and model is an exact versioned ID via providers.py."""
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(
            f"Unsupported sandbox worker agent {agent!r}; expected one of {', '.join(SUPPORTED_AGENTS)}"
        )
    adapter = providers.get_provider(agent)
    if adapter is None:
        raise ValueError(f"Provider adapter for {agent!r} is not registered")
    if not providers.exact_model(agent, model):
        raise ValueError(
            f"Exact versioned model ID required for {agent!r}; rejected {model!r}"
        )
    return adapter


def is_clean_baseline(root: Path) -> bool:
    """True when the checkout has no staged, unstaged, or untracked non-ignored changes."""
    status = _git_text(root, "status", "--porcelain", "--untracked-files=normal")
    return not status.strip()


def require_clean_baseline(root: Path) -> str:
    """Ensure the checkout is on a clean commit and return its full HEAD SHA."""
    head = _git_text(root, "rev-parse", "HEAD").strip()
    if not _FULL_SHA_RE.fullmatch(head):
        raise ValueError("Checkout HEAD is not a valid commit SHA")
    if not is_clean_baseline(root):
        raise ValueError(
            "Refusing to launch sandbox worker on a dirty checkout; "
            "commit or stash uncommitted changes first"
        )
    return head


def is_protected_control(path: str) -> bool:
    """True when a POSIX relative path touches workflow controls, specs, or review evidence."""
    normalized = path.replace("\\", "/").strip("/")
    if not normalized:
        return False
    parts = tuple(segment.casefold() for segment in normalized.split("/"))
    return task_scope.is_workflow_control(parts)


def _approved_sensitive_from_spec(spec_path: Path) -> set[str]:
    """Extract explicitly authorized sensitive paths from agent-task or ## Sensitive files."""
    approved: set[str] = set()
    try:
        block = task_plan.load_block(spec_path, required=False)
        worker = block.get("implementer", {})
        if isinstance(worker, dict):
            for item in worker.get("sensitive", []):
                if isinstance(item, str) and item:
                    approved.add(item)
    except ValueError:
        pass
    text = spec_path.read_text(encoding="utf-8")
    for line in task_plan.sensitive_section(text):
        for match in re.finditer(r"`([^`]+)`\W+\w+\W+\w+", line):
            candidate = match.group(1).strip()
            if candidate:
                approved.add(candidate)
    return approved


def build_agent_argv(
    *,
    agent: str,
    model: str,
    confinement: str,
    root: Path,
    binary: str,
    keep_env: tuple[str, ...] = (),
    clean_env: Mapping[str, str] | None = None,
    docker_bin: str = "docker",
    docker_image: str = DEFAULT_DOCKER_IMAGE,
) -> list[str]:
    """Build the native sandboxed argv for Claude or Codex (worktree or docker confinement)."""
    if confinement not in CONFINEMENTS:
        raise ValueError(
            f"Unsupported confinement {confinement!r}; expected one of {', '.join(CONFINEMENTS)}"
        )
    if confinement == "worktree-sandbox":
        if agent == "codex":
            return [
                binary,
                "exec",
                "--sandbox",
                "workspace-write",
                "--model",
                model,
                "-C",
                str(root),
                "-",
            ]
        if agent == "claude":
            return [
                binary,
                "--print",
                "--model",
                model,
                "--permission-mode",
                "acceptEdits",
                "--setting-sources",
                "",
            ]
        raise ValueError(f"Unsupported sandbox worker agent {agent!r}")

    # docker-sandbox wraps the native CLI inside an isolated container mounted at /workspace.
    env_flags: list[str] = []
    present = set(clean_env.keys()) if clean_env is not None else set()
    for key in DOCKER_SAFE_PASS_KEYS:
        if key in present:
            env_flags.extend(["-e", key])
    for key in keep_env:
        if key in present and key not in DOCKER_SAFE_PASS_KEYS:
            env_flags.extend(["-e", key])

    if agent == "codex":
        inner = [
            "codex",
            "exec",
            "--sandbox",
            "workspace-write",
            "--model",
            model,
            "-C",
            "/workspace",
            "-",
        ]
    elif agent == "claude":
        inner = [
            "claude",
            "--print",
            "--model",
            model,
            "--permission-mode",
            "acceptEdits",
            "--setting-sources",
            "",
        ]
    else:
        raise ValueError(f"Unsupported sandbox worker agent {agent!r}")

    return [
        docker_bin,
        "run",
        "--rm",
        "-i",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--workdir",
        "/workspace",
        "-v",
        f"{root}:/workspace",
        *env_flags,
        docker_image,
        *inner,
    ]


def build_worker_prompt(
    *,
    spec: str,
    intent: dict[str, Any],
    spec_text: str,
    base_sha: str,
    confinement: str,
) -> str:
    """Render the worker prompt highlighting Goal, Invariants, Acceptance, and boundaries."""
    title = intent.get("title") or spec
    goal = intent.get("goal") or "(see full spec below)"
    invariants = task_plan.bullet_list(intent.get("invariants", []))
    acceptance = task_plan.bullet_list(intent.get("acceptance", []))
    out_of_scope = task_plan.bullet_list(intent.get("out_of_scope", []))

    return f"""# Sandboxed Worker Assignment: {title}

- Spec: `{spec}`
- Baseline commit: `{base_sha}`
- Confinement: `{confinement}`

## Goal
{goal}

## Non-negotiable Invariants
{invariants}

## Acceptance Criteria
{acceptance}

## Out of Scope
{out_of_scope}

## Sandbox Boundaries
- You are running in an isolated worktree checkout with ambient cloud/DB/CI/API
  credentials stripped.
- You may edit project files and run local tests, linters, and type checks to iterate
  until every acceptance criterion passes and every invariant holds.
- Do NOT modify workflow controls (`.agents/`, `.claude/`, `.codex/`, `.opencode/`,
  `.github/`, `.githooks/`, `AGENTS.md`, `CLAUDE.md`, `specs/`) or unapproved sensitive
  files.
- Do NOT push branches, access remote services, or alter git remotes/config.
- The coordinator will inspect the complete diff, run base-trusted gates, and run a fresh
  cross-provider review against the invariants and acceptance criteria above.

## Approved Spec (`{spec}`)
{spec_text.rstrip()}
"""


def _collect_changes(root: Path, base_sha: str) -> tuple[str, list[str], str]:
    """Capture current HEAD, all changed/untracked paths since base_sha, and git diff --stat."""
    head_sha = _git_text(root, "rev-parse", "HEAD").strip()
    changed: list[str] = []

    def _add_lines(raw: str) -> None:
        for line in raw.splitlines():
            normalized = line.strip().replace("\\", "/")
            if normalized:
                changed.append(normalized)

    if head_sha != base_sha:
        _add_lines(_git_text(root, "diff", "--name-only", "--no-renames", base_sha, head_sha))
    # Tracked staged + unstaged modifications/deletions relative to HEAD.
    _add_lines(_git_text(root, "diff", "--name-only", "--no-renames", "HEAD"))
    # Untracked non-ignored files created by the worker.
    untracked_raw = _git_text(root, "ls-files", "--others", "--exclude-standard")
    untracked: list[str] = []
    for line in untracked_raw.splitlines():
        normalized = line.strip().replace("\\", "/")
        if normalized:
            untracked.append(normalized)
            changed.append(normalized)

    unique_changed = sorted(set(changed))
    diff_stat = _git_text(root, "diff", "--stat", "--no-renames", base_sha).rstrip()
    if untracked:
        untracked_section = "\n".join(f" {path} (untracked)" for path in sorted(set(untracked)))
        diff_stat = f"{diff_stat}\n{untracked_section}".strip()
    return head_sha, unique_changed, diff_stat


def _trusted_sensitive_patterns(root: Path, base_sha: str) -> list[str]:
    loaded = policy.try_base_config(root, base_sha)
    if loaded is not None:
        _, config = loaded
        return policy.sensitive_patterns(config)
    return policy.sensitive_patterns()


def run_sandbox_worker(
    root: Path,
    *,
    spec: str,
    agent: str,
    model: str,
    out: Path | None = None,
    confinement: str = DEFAULT_CONFINEMENT,
    keep_env: Iterable[str] = (),
    timeout: int = DEFAULT_TIMEOUT,
    dry_run: bool = False,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    source_env: Mapping[str, str] | None = None,
    binary: str | None = None,
    docker_bin: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Preview (--dry-run) or execute a sandboxed native coding worker and write worker-receipt.json."""
    resolved_root = root.resolve()
    task_scope.relative(spec)
    spec_path = resolved_root / spec
    if not spec_path.is_file():
        raise ValueError(f"Spec file does not exist: {spec}")
    task_plan.require_approved(resolved_root, spec)

    adapter = validate_agent_and_model(agent, model)
    if confinement not in CONFINEMENTS:
        raise ValueError(
            f"Unsupported confinement {confinement!r}; expected one of {', '.join(CONFINEMENTS)}"
        )
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("--timeout must be a positive integer number of seconds")

    intent = task_plan.parse_intent_spec(spec_path)
    keep_tuple = parse_keep_env(keep_env)
    clean_env, scrubbed_env_keys = scrub_environment(source_env, keep_tuple)

    base_sha = _git_text(resolved_root, "rev-parse", "HEAD").strip()
    if not _FULL_SHA_RE.fullmatch(base_sha):
        raise ValueError("Checkout HEAD is not a valid commit SHA")
    baseline_clean = is_clean_baseline(resolved_root)

    out_dir = (
        out.resolve()
        if out is not None
        else (resolved_root / ".tmp" / "sandbox-workers" / f"{base_sha}-{agent}")
    )

    binary_resolved = True
    if binary is not None:
        resolved_binary = binary
    elif confinement == "docker-sandbox":
        resolved_binary = adapter.binary_name or agent
    else:
        try:
            resolved_binary = adapter.resolve_executable(resolved_root)
        except (FileNotFoundError, ValueError):
            if not dry_run:
                raise
            resolved_binary = adapter.binary_name or agent
            binary_resolved = False

    resolved_docker = docker_bin or "docker"
    if confinement == "docker-sandbox" and docker_bin is None:
        try:
            resolved_docker = executables.host_executable("docker", resolved_root)
        except (FileNotFoundError, ValueError):
            if not dry_run:
                raise
            resolved_docker = "docker"
            binary_resolved = False

    argv = build_agent_argv(
        agent=agent,
        model=model,
        confinement=confinement,
        root=resolved_root,
        binary=resolved_binary,
        keep_env=keep_tuple,
        clean_env=clean_env,
        docker_bin=resolved_docker,
        docker_image=docker_image,
    )

    if dry_run:
        return {
            "dry_run": True,
            "confinement": confinement,
            "agent": agent,
            "model": model,
            "spec": spec,
            "base_sha": base_sha,
            "baseline_clean": baseline_clean,
            "out": str(out_dir),
            "argv": argv,
            "binary_resolved": binary_resolved,
            "scrubbed_env_keys": scrubbed_env_keys,
            "kept_env_keys": sorted(clean_env.keys()),
            "keep_env": list(keep_tuple),
            "timeout": timeout,
            "intent": intent,
            "post_run_checks": [
                "require_clean_commit_baseline",
                "capture_head_sha_and_diff_stat",
                "detect_protected_workflow_control_modifications",
                "detect_sensitive_path_modifications",
                "write_worker_receipt_json",
            ],
        }

    # Refuse dirty checkouts before launching the worker.
    require_clean_baseline(resolved_root)

    spec_text = spec_path.read_text(encoding="utf-8")
    prompt = build_worker_prompt(
        spec=spec,
        intent=intent,
        spec_text=spec_text,
        base_sha=base_sha,
        confinement=confinement,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "prompt.md").write_text(prompt, encoding="utf-8", newline="\n")

    exec_fn = subprocess.run if runner is None else runner
    timed_out = False
    error_msg: str | None = None
    try:
        completed = exec_fn(
            argv,
            input=prompt,
            cwd=resolved_root,
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        returncode = completed.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        raw_out = exc.stdout or ""
        raw_err = exc.stderr or ""
        stdout = (
            raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else raw_out
        )
        stderr = (
            raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else raw_err
        )
        returncode = -1
        error_msg = f"Sandbox worker timed out after {timeout}s"

    (out_dir / "stdout.log").write_text(stdout, encoding="utf-8", newline="\n")
    (out_dir / "stderr.log").write_text(stderr, encoding="utf-8", newline="\n")

    head_sha, changed_paths, diff_stat = _collect_changes(resolved_root, base_sha)
    (out_dir / "diff.stat").write_text(
        (diff_stat + "\n") if diff_stat else "(no diff)\n", encoding="utf-8", newline="\n"
    )

    protected_controls = [p for p in changed_paths if is_protected_control(p)]
    sensitive_patterns = _trusted_sensitive_patterns(resolved_root, base_sha)
    detected_sensitive = policy.sensitive_paths(changed_paths, sensitive_patterns)
    approved_sensitive = _approved_sensitive_from_spec(spec_path)
    unapproved_sensitive = [p for p in detected_sensitive if p not in approved_sensitive]

    policy_violations: list[str] = []
    if protected_controls:
        policy_violations.append(
            "Protected workflow control paths modified: " + ", ".join(protected_controls)
        )
    if unapproved_sensitive:
        policy_violations.append(
            "Unapproved sensitive paths modified: " + ", ".join(unapproved_sensitive)
        )

    if not timed_out and returncode != 0 and error_msg is None:
        detail = stderr.strip()[:300]
        error_msg = f"Sandbox worker exited with code {returncode}" + (
            f": {detail}" if detail else ""
        )
    if policy_violations and error_msg is None:
        error_msg = "; ".join(policy_violations)

    ok = (not timed_out) and (returncode == 0) and (not policy_violations)
    receipt: dict[str, Any] = {
        "version": 1,
        "confinement": confinement,
        "agent": agent,
        "model": model,
        "spec": spec,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff_stat": diff_stat,
        "changed_paths": changed_paths,
        "sensitive_paths": detected_sensitive,
        "unapproved_sensitive_paths": unapproved_sensitive,
        "protected_control_touched": bool(protected_controls),
        "protected_control_paths": protected_controls,
        "policy_violations": policy_violations,
        "returncode": returncode,
        "timed_out": timed_out,
        "ok": ok,
        "scrubbed_env_keys": scrubbed_env_keys,
        "kept_env_keys": sorted(clean_env.keys()),
        "argv": argv,
        "intent": intent,
        "error": error_msg,
    }
    task_scope.atomic_json(out_dir / "worker-receipt.json", receipt)
    return receipt


def _format_dry_run(plan: dict[str, Any]) -> str:
    intent = plan["intent"]
    lines = [
        f"sandbox-worker dry-run ({plan['confinement']})",
        f"  agent:          {plan['agent']} ({plan['model']})",
        f"  spec:           {plan['spec']}",
        f"  base_sha:       {plan['base_sha']} (clean={plan['baseline_clean']})",
        f"  out:            {plan['out']}",
        f"  command:        {' '.join(plan['argv'])}",
        f"  scrubbed_env:   {len(plan['scrubbed_env_keys'])} keys stripped",
        f"  kept_env:       {', '.join(plan['kept_env_keys']) or '(none)'}",
        "  invariants:",
    ]
    invariants = intent.get("invariants") or []
    if invariants:
        lines.extend(f"    - {item}" for item in invariants)
    else:
        lines.append("    - (none)")
    lines.append("  post_run_checks:")
    lines.extend(f"    - {check}" for check in plan["post_run_checks"])
    return "\n".join(lines)


def _format_receipt(receipt: dict[str, Any], out_dir: Path) -> str:
    verdict = "PASS" if receipt["ok"] else "FAIL"
    lines = [
        f"sandbox-worker: {verdict} ({receipt['confinement']}, {receipt['agent']} {receipt['model']})",
        f"  base..head:     {receipt['base_sha']}..{receipt['head_sha']}",
        f"  changed_paths:  {len(receipt['changed_paths'])}",
        f"  sensitive:      {', '.join(receipt['sensitive_paths']) or '(none)'}",
        f"  protected_hit:  {receipt['protected_control_touched']}",
        f"  returncode:     {receipt['returncode']}",
        f"  receipt:        {out_dir / 'worker-receipt.json'}",
    ]
    if receipt.get("error"):
        lines.append(f"  error:          {receipt['error']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, help="Relative path to the approved committed spec")
    parser.add_argument(
        "--agent",
        required=True,
        choices=list(SUPPORTED_AGENTS),
        help="Native coding agent CLI to run",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="Exact versioned model ID validated via providers.py",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Directory for worker-receipt.json and logs (default: .tmp/sandbox-workers/<head>-<agent>)",
    )
    parser.add_argument(
        "--confinement",
        choices=list(CONFINEMENTS),
        default=DEFAULT_CONFINEMENT,
        help=f"Sandbox confinement mode (default: {DEFAULT_CONFINEMENT})",
    )
    parser.add_argument(
        "--keep-env",
        action="append",
        default=[],
        help="Explicitly preserve an environment variable (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Maximum worker runtime in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--docker-image",
        default=DEFAULT_DOCKER_IMAGE,
        help=f"Container image used with --confinement docker-sandbox (default: {DEFAULT_DOCKER_IMAGE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview scrubbed env keys, command, spec invariants, and post-run checks with 0 model calls",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    args = parser.parse_args(argv)
    try:
        root = policy.project_root().resolve()
        result = run_sandbox_worker(
            root,
            spec=args.spec,
            agent=args.agent,
            model=args.model,
            out=args.out,
            confinement=args.confinement,
            keep_env=args.keep_env,
            timeout=args.timeout,
            dry_run=args.dry_run,
            docker_image=args.docker_image,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"sandbox-worker: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(_format_dry_run(result))
        return 0

    out_dir = (
        args.out.resolve()
        if args.out is not None
        else (root / ".tmp" / "sandbox-workers" / f"{result['base_sha']}-{args.agent}")
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_receipt(result, out_dir))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
