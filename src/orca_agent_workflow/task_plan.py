#!/usr/bin/env python3
"""Turn an approved spec's agent-task block into a scoped manifest and brief.

The coordinator runs this from the task checkout. It writes only under ignored
``.tmp/``: ``.tmp/agent-tasks/<head>-<role>/`` for the manifest and brief, and for
reviewers ``.tmp/agent-reviews/<head>/`` for the evidence. Every readable path is
listed in the brief, because scoped clients cannot list directories.
"""

from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from orca_agent_workflow import policy, task_scope

BLOCK = re.compile(r"^```agent-task\n(.*?)\n```$", re.MULTILINE | re.DOTALL)
STATUS_LINE = re.compile(
    r'status:[ \t]*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\']+))(?:[ \t]+#.*)?[ \t]*$'
)
STANDARDS = ["AGENTS.md"]
IMPLEMENTER_CONTEXT = [".agents/docs/roles/implementer.md"]
REVIEWER_CONTEXT = [
    "CLAUDE.md",
    ".agents/skills/review-pr/SKILL.md",
    ".agents/skills/review-pr/references/reviewer.md",
]
REVIEW_EVIDENCE = (
    "base-AGENTS.md",
    "changed-paths.txt",
    "full.diff",
    "sensitive-paths.txt",
)
OPTIONAL_REVIEW_EVIDENCE = ("coordinator-checks.md",)


def git(root: Path, *args: str, errors: str = "strict") -> str:
    return task_scope.git_bytes(root, *args).decode("utf-8", errors=errors)


def strings(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"agent-task {where} must be a list of paths")
    return value


def load_block(spec: Path) -> dict[str, Any]:
    """Parse the single agent-task block strictly; unknown or misspelled keys are refused."""
    text = spec.read_text(encoding="utf-8")
    found = BLOCK.findall(text)
    if len(found) != 1:
        raise ValueError("The spec needs exactly one ```agent-task block")
    block = json.loads(found[0])
    if not isinstance(block, dict) or set(block) - {"tier", "implementer", "review"}:
        raise ValueError("agent-task keys are tier, implementer and review")
    if block.get("tier") not in ("light", "full"):
        raise ValueError("agent-task needs tier light or full")
    worker = block.get("implementer")
    review = block.get("review", {"read": []})
    if not isinstance(worker, dict) or set(worker) != {"read", "write", "sensitive"}:
        raise ValueError("agent-task implementer needs exactly read, write and sensitive")
    if not isinstance(review, dict) or set(review) != {"read"}:
        raise ValueError("agent-task review needs exactly read")
    for key in ("read", "write", "sensitive"):
        strings(worker[key], f"implementer.{key}")
    strings(review["read"], "review.read")
    block["review"] = review
    if worker["sensitive"]:
        if block["tier"] != "full":
            raise ValueError("Sensitive files require tier full")
        lines = sensitive_section(text)
        missing = [
            s
            for s in worker["sensitive"]
            if not any(re.search(rf"`{re.escape(s)}`\W+\w+\W+\w+", line) for line in lines)
        ]
        if missing:
            raise ValueError("Name each sensitive file with its reason: " + ", ".join(missing))
    return block


def sensitive_section(text: str) -> list[str]:
    """Lines of the '## Sensitive files' section, up to the next heading."""
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("#"):
            inside = bool(re.match(r"#+\s+Sensitive files\b", line))
            continue
        if inside:
            lines.append(line)
    return lines


def frontmatter_status(text: str) -> str | None:
    """Return the single status value from a leading YAML frontmatter block, or None."""
    lines = text.splitlines()
    if not lines or lines[0].rstrip(" \t") != "---":
        return None
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.rstrip(" \t") == "---":
            end = index
            break
    if end is None:
        return None
    statuses: list[str | None] = []
    for line in lines[1:end]:
        if re.match(r"status:[ \t]*", line):
            match = STATUS_LINE.fullmatch(line)
            statuses.append(
                next(g for g in match.groups() if g is not None) if match else None
            )
    if len(statuses) != 1:
        return None
    return statuses[0]


def require_approved(root: Path, spec: str) -> None:
    """The spec must be approved and committed unchanged at HEAD before it grants anything."""
    status = frontmatter_status((root / spec).read_text(encoding="utf-8"))
    if status not in ("approved", "implemented"):
        raise ValueError("The spec must have status approved before planning")
    try:
        task_scope.git_bytes(root, "diff", "--quiet", "HEAD", "--", spec)
        task_scope.git_bytes(root, "cat-file", "-e", f"HEAD:{spec}")
    except subprocess.CalledProcessError as exc:
        raise ValueError("Commit the approved spec unchanged before planning") from exc


def is_readable_regular_file(root: Path, value: str) -> bool:
    """True when value is an existing regular file with one link and no symlinks."""
    try:
        task_scope.relative(value)
        p = root / value
        if not p.parent.is_dir():
            return False
        linfo = p.lstat()
        if not stat.S_ISREG(linfo.st_mode) or linfo.st_nlink != 1:
            return False
        if getattr(linfo, "st_file_attributes", 0) & task_scope.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        if p.resolve() != p:
            return False
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def diff_entries(
    root: Path, flags: tuple[str, ...], base: str, head: str
) -> tuple[list[str], list[str], dict[str, str]]:
    """Return (changed, deleted, new_modes) between base and head."""
    raw = git(root, "diff", "--raw", "-z", *flags, base, head, errors="replace")
    tokens = raw.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    changed: list[str] = []
    deleted: list[str] = []
    modes: dict[str, str] = {}
    for i in range(0, len(tokens) - 1, 2):
        meta = tokens[i].lstrip(":").split()
        path = tokens[i + 1]
        if len(meta) < 5 or not path:
            continue
        new_mode, status = meta[1], meta[4]
        if status.startswith("D"):
            deleted.append(path)
        else:
            changed.append(path)
            modes[path] = new_mode
    return changed, deleted, modes


def unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def write_manifest(out: Path, data: dict[str, Any]) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    manifest = out / "scope.json"
    task_scope.atomic_json(manifest, data)
    task_scope.Scope(manifest)  # validate with the broker's own rules before use
    return manifest


def path_list(paths: list[str]) -> str:
    return "\n".join(f"- `{p}`" for p in paths) if paths else "- (none)"


def default_base(root: Path) -> str:
    """Where the implementer's trusted policy comes from: the reviewed default branch."""
    try:
        return git(root, "merge-base", "HEAD", "origin/HEAD").strip()
    except subprocess.CalledProcessError:
        raise ValueError("No origin/HEAD to trust; pass --base with a reviewed commit")


def trusted(root: Path, base: str) -> dict[str, Any]:
    """Manifest fields that pin the policy to a reviewed commit."""
    _, config = policy.base_config(root, base)
    return {"policy_base": base, "sensitive_extra": config.get("sensitive_patterns", [])}


def plan_implementer(
    root: Path, spec: str, block: dict[str, Any], hours: float, base: str | None = None
) -> Path:
    head = git(root, "rev-parse", "HEAD").strip()
    require_approved(root, spec)
    base = base or default_base(root)
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("--base must be a full commit SHA")
    worker = block["implementer"]
    trusted_policy = trusted(root, base)
    read = unique(STANDARDS + [spec] + IMPLEMENTER_CONTEXT + worker["read"])
    data = {
        "version": 3,
        "root": str(root),
        "head": head,
        "role": "implementer",
        "approval_reference": f"Approved spec {spec} at {head} (tier {block['tier']})",
        "expires_at": time.time() + hours * 3600,
        "read": read,
        "write": worker["write"],
        "sensitive": worker["sensitive"],
        "commands": {},
        "runtime_read": [],
        "infrastructure": [],
        **trusted_policy,
    }
    out = root / ".tmp/agent-tasks" / f"{head}-implementer"
    write_manifest(out, data)
    (out / "brief.md").write_text(
        f"""Implement the approved spec `{spec}` at head `{head}`. Follow `AGENTS.md` and
`.agents/docs/roles/implementer.md`. Tier: {block['tier']}.

Your client exposes only task-scoped file tools, a scope-question tool and report. It
cannot list directories, so every path you may read is listed below. Read responses are
paged: follow next_offset until null. Read the spec completely before writing.

Readable paths:
{path_list(read)}

Writable paths (create or overwrite only these; existing ones are readable too):
{path_list(data["write"])}

Sensitive paths (gate, build or deploy inputs; change them only as the spec says, and
explain each change in your report):
{path_list(data["sensitive"])}

You cannot run commands. Report checks as not run; the coordinator runs gates. If
something is ambiguous, ask with task.request_scope and end your turn; on an Orca wake,
read replies with task.mailbox. When done, call task.report with the exact Task and
Dispatch IDs injected by Orca and: changed files and purpose, verification (not run),
and deviations, assumptions and risks.
""", encoding="utf-8", newline="\n"
    )
    return out


def plan_reviewer(
    root: Path,
    spec: str,
    block: dict[str, Any],
    hours: float,
    base: str,
    coordinator_checks: Path | None = None,
) -> Path:
    head = git(root, "rev-parse", "HEAD").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("--base must be a full commit SHA")
    require_approved(root, spec)
    trusted_policy = trusted(root, base)
    evidence = root / ".tmp/agent-reviews" / head
    evidence.mkdir(parents=True, exist_ok=True)
    try:
        base_agents = git(root, "show", f"{base}:AGENTS.md", errors="replace")
    except subprocess.CalledProcessError:
        base_agents = f"(AGENTS.md absent at base {base})\n"
    (evidence / "base-AGENTS.md").write_text(base_agents, encoding="utf-8", newline="\n")
    flags = ("--no-renames", "--no-ext-diff", "--no-textconv")
    (evidence / "full.diff").write_text(
        git(root, "diff", *flags, base, head, errors="replace"), encoding="utf-8", newline="\n"
    )
    changed, deleted, modes = diff_entries(root, flags, base, head)
    (evidence / "changed-paths.txt").write_text(
        "\n".join(changed + deleted) + "\n", encoding="utf-8", newline="\n"
    )
    patterns = policy.sensitive_patterns(trusted_policy["sensitive_extra"])
    sensitive = policy.sensitive_paths(changed, patterns) + [
        f"{p} (deleted)" for p in policy.sensitive_paths(deleted, patterns)
    ]
    (evidence / "sensitive-paths.txt").write_text(
        "\n".join(sensitive) + "\n", encoding="utf-8", newline="\n"
    )
    if coordinator_checks is not None:
        checks_text = coordinator_checks.read_text(encoding="utf-8", errors="replace")
        (evidence / "coordinator-checks.md").write_text(
            checks_text, encoding="utf-8", newline="\n"
        )
    readable = [
        path
        for path in changed
        if modes.get(path) in ("100644", "100755") and is_readable_regular_file(root, path)
    ]
    rel = evidence.relative_to(root).as_posix()
    files = [f"{rel}/{name}" for name in REVIEW_EVIDENCE]
    for name in OPTIONAL_REVIEW_EVIDENCE:
        candidate = f"{rel}/{name}"
        if is_readable_regular_file(root, candidate):
            files.append(candidate)
    files.sort()
    read = unique(
        STANDARDS + REVIEWER_CONTEXT + [spec] + readable + block["review"]["read"] + files
    )
    data = {
        "version": 3,
        "root": str(root),
        "head": head,
        "role": "reviewer",
        "approval_reference": f"Fresh review of {base}..{head} for approved spec {spec}",
        "expires_at": time.time() + hours * 3600,
        "read": read,
        "write": [],
        "sensitive": [],
        "commands": {},
        "runtime_read": [],
        "infrastructure": [],
        **trusted_policy,
    }
    out = root / ".tmp/agent-tasks" / f"{head}-reviewer"
    write_manifest(out, data)
    (out / "brief.md").write_text(
        f"""Independently review the complete change {base}..{head} for the approved spec
`{spec}` (tier {block['tier']}). Do not implement changes. You are a fresh session,
independent of the planner and implementer.

Your client exposes only task-scoped read tools, a scope-question tool and report. It
cannot list directories, so every path you may read is listed below. Read responses are
paged: follow next_offset until null. Read `{rel}/full.diff` completely.

Sensitive files changed (examine each one's diff explicitly and name it in your report):
{path_list(sensitive)}

Readable paths:
{path_list(read)}

Return a complete report: base and head; verdict pass, changes_requested or blocked,
stated at the top; coverage and gaps; each finding with an ID, severity, path and line,
the concrete problem and whether it blocks; remaining limitations. Never certify
coverage you did not achieve.

If your client has `task.report`, finish with it, using the exact Task and Dispatch IDs
injected by Orca; ask questions with `task.request_scope`, end your turn, and read replies
with `task.mailbox`. Otherwise reply with the complete report as your final message.
""", encoding="utf-8", newline="\n"
    )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--role", required=True, choices=["implementer", "reviewer"])
    parser.add_argument(
        "--base",
        help="Full reviewed base SHA; its .agents/workflow.json is the trusted policy "
        "(required for reviewers; implementers default to the merge base with origin/HEAD)",
    )
    parser.add_argument("--hours", type=float, default=3.0)
    parser.add_argument(
        "--coordinator-checks",
        type=Path,
        help="Optional coordinator check summary copied to coordinator-checks.md for reviewers",
    )
    args = parser.parse_args()
    root = policy.project_root().resolve()
    spec = args.spec
    task_scope.relative(spec)
    block = load_block(root / spec)
    if args.role == "implementer":
        if args.coordinator_checks is not None:
            parser.error("--coordinator-checks is only supported for reviewers")
        out = plan_implementer(root, spec, block, args.hours, args.base)
    else:
        if not args.base:
            parser.error("--base is required for reviewers")
        out = plan_reviewer(root, spec, block, args.hours, args.base, args.coordinator_checks)
    print(json.dumps({"manifest": str(out / "scope.json"), "brief": str(out / "brief.md")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
