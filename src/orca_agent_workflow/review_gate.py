#!/usr/bin/env python3
"""Validate local, head/base-bound review evidence; never launch or merge anything.

This validates coordinator-recorded evidence, not a signed model attestation or
GitHub branch protection. The coordinator must corroborate model/session identity
against the saved Orca receipt and provider transcript before writing the record.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from orca_agent_workflow import __version__, providers, task_scope

# Exact, versioned model IDs only; bare aliases (such as "opus", "gpt", "latest",
# "default", "auto") and shell metacharacters never qualify.
MODEL_ID = {
    name: providers.PROVIDERS[name].model_pattern
    for name in ("claude", "codex", "gemini")
}
# Why the planner's provider may also review: the other provider genuinely could not run.
FALLBACK_REASONS = {"quota_exhausted", "launch_failed", "unqualified", "model_unavailable"}
FAILED_RECEIPT_STATUSES = {
    "failed",
    "fail",
    "error",
    "errored",
    "blocked",
    "timeout",
    "timed_out",
    "cancelled",
    "canceled",
    "aborted",
    "revoked",
    "rejected",
    "crashed",
    "killed",
    "pending",
    "incomplete",
}
FAILED_RECEIPT_STATES = FAILED_RECEIPT_STATUSES | {"running", "not_started"}
IGNORED_ARTIFACT_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".appledouble"}
IGNORED_ARTIFACT_FILES = {
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    "ehthumbs.db",
    "ehthumbs_vista.db",
}
IGNORED_ARTIFACT_SUFFIXES = (".pyc", ".pyo")


def exact_model(agent: Any, model: Any, *, role: str | None = None) -> bool:
    return providers.exact_model(agent, model, role=role)


def enabled_reviewers(policy: dict[str, Any]) -> list[dict[str, Any]]:
    """Exact, enabled reviewer profiles from the trusted (reviewed-base) policy."""
    return enabled_profiles(policy, "reviewer")


def enabled_profiles(policy: dict[str, Any], role: str) -> list[dict[str, Any]]:
    """Exact, enabled profiles for one role from the trusted (reviewed-base) policy."""
    profiles = policy.get("roles", {}).get(role) if policy.get("version") == 2 else None
    if not isinstance(profiles, list):
        return []
    return [
        p
        for p in profiles
        if isinstance(p, dict)
        and p.get("enabled") is True
        and exact_model(p.get("agent"), p.get("model"), role=role)
    ]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def provider_preference_errors(
    record: dict[str, Any],
    policy: dict[str, Any],
    reviewer: dict[str, Any],
    allowed: list[dict[str, Any]],
) -> list[str]:
    """The planner's provider reviews only as a disclosed fallback.

    The fallback applies only while the trusted policy enables a reviewer from another
    provider; a single-provider policy has nothing to fall back from. A human-planned
    change has no planner provider to avoid.
    """
    errors: list[str] = []
    planner = record.get("planner")
    if not isinstance(planner, dict):
        planner = {}
    same_provider = False
    if planner.get("agent") != "human":
        if not any(
            p["agent"] == planner.get("agent") and p["model"] == planner.get("model")
            for p in enabled_profiles(policy, "planner")
        ):
            errors.append("planner is not an enabled exact policy profile")
        other_provider = any(p["agent"] != planner.get("agent") for p in allowed)
        same_provider = other_provider and planner.get("agent") == reviewer.get("agent")
    fallback = record.get("cross_provider_fallback")
    if same_provider:
        reason = fallback.get("reason") if isinstance(fallback, dict) else None
        if not isinstance(reason, str) or reason not in FALLBACK_REASONS:
            errors.append("same-provider review needs a cross_provider_fallback reason")
    elif fallback is not None:
        errors.append("cross_provider_fallback is only valid for a same-provider review")
    return errors


def validate_review(
    record: Any, policy: dict[str, Any], *, head: str, base: str, policy_digest: str
) -> list[str]:
    """Return all defects; missing, stale, incomplete, or malformed records fail."""
    if not isinstance(record, dict):
        return ["review record must be an object"]
    errors: list[str] = []
    if record.get("version") != 1 or isinstance(record.get("version"), bool):
        errors.append("unsupported record version")
    for key, expected in (("head_sha", head), ("base_sha", base)):
        if not re.fullmatch(r"[0-9a-f]{40}", expected):
            errors.append(f"expected {key} must be a full commit SHA")
        if record.get(key) != expected:
            errors.append(f"stale or missing {key}")
    if record.get("repository") != policy["repository"]:
        errors.append("wrong repository")
    if record.get("policy_sha256") != policy_digest:
        errors.append("review policy changed")
    if record.get("verdict") != "pass":
        errors.append("review has not passed")
    reviewer = record.get("reviewer")
    if not isinstance(reviewer, dict):
        reviewer = {}
    allowed = enabled_reviewers(policy)
    if not allowed:
        errors.append("trusted policy has no enabled reviewer profile")
    profile = {"agent": reviewer.get("agent"), "model": reviewer.get("requested_model")}
    if not any(p["agent"] == profile["agent"] and p["model"] == profile["model"] for p in allowed):
        errors.append("reviewer is not an enabled exact policy profile")
    if policy.get("reviewer_provider_differs_from_planner") == "preferred":
        errors.extend(provider_preference_errors(record, policy, reviewer, allowed))
    if reviewer.get("effective_model") != reviewer.get("requested_model"):
        errors.append("wrong or unverified effective_model; model fallback is not accepted")
    for field in ("session_id", "dispatch_id"):
        if not isinstance(reviewer.get(field), str) or not reviewer[field].strip():
            errors.append(f"missing reviewer {field}")
    if reviewer.get("fresh_session") is not True:
        errors.append("reviewer must be a fresh session")
    if reviewer.get("agent") == "codex":
        codex_adapter = providers.get_provider("codex")
        expected_evidence = (
            codex_adapter.model_evidence
            if codex_adapter and codex_adapter.model_evidence
            else "codex-session-turn-context"
        )
        # Codex reports no served model; its session file records the client-side turn
        # model. Weaker than a response-level model and documented as such.
        if reviewer.get("model_evidence") != expected_evidence:
            errors.append(f"Codex reviewer needs {expected_evidence} model evidence")
        if not re.fullmatch(r"[0-9a-f]{64}", str(reviewer.get("qualification_sha256", ""))):
            errors.append("Codex reviewer needs the qualification digest")
    elif reviewer.get("agent") == "gemini":
        gemini_adapter = providers.get_provider("gemini")
        expected_evidence = (
            gemini_adapter.model_evidence
            if gemini_adapter and gemini_adapter.model_evidence
            else "gemini-session-metadata"
        )
        if reviewer.get("model_evidence") != expected_evidence:
            errors.append(f"Gemini reviewer needs {expected_evidence} model evidence")
        if not re.fullmatch(r"[0-9a-f]{64}", str(reviewer.get("qualification_sha256", ""))):
            errors.append("Gemini reviewer needs the qualification digest")
    sensitive = record.get("sensitive_files_reviewed")
    if not isinstance(sensitive, list) or not all(isinstance(s, str) for s in sensitive):
        errors.append("sensitive_files_reviewed must be an explicit list, including when empty")
    author = record.get("implementer_session_id")
    authorship = record.get("implementation_authorship")
    if authorship == "agent":
        if not isinstance(author, str) or not author.strip():
            errors.append("unknown implementer session; independence is unverified")
    elif authorship == "human":
        if author is not None:
            errors.append("human authorship must not hide an agent session")
    else:
        errors.append("implementation authorship is unknown")
    if isinstance(author, str) and author == reviewer.get("session_id"):
        errors.append("implementer cannot review its own work")
    coverage = record.get("coverage")
    if not isinstance(coverage, dict):
        coverage = {}
    for field in ("complete_diff", "acceptance_criteria", "test_evidence"):
        if coverage.get(field) is not True:
            errors.append(f"review coverage incomplete: {field}")
    findings = record.get("findings")
    if not isinstance(findings, list):
        errors.append("findings must be an explicit list, including when empty")
    else:
        for finding in findings:
            if not isinstance(finding, dict) or not isinstance(finding.get("blocking"), bool):
                errors.append("malformed finding")
            elif finding["blocking"] and finding.get("status") != "resolved":
                errors.append("unresolved blocking finding")
    if not isinstance(record.get("summary"), str) or not record["summary"].strip():
        errors.append("missing review summary")
    for field in ("launch_receipt_sha256", "review_report_sha256"):
        if not isinstance(record.get(field), str) or not re.fullmatch(
            r"[0-9a-f]{64}", record[field]
        ):
            errors.append(f"missing evidence digest: {field}")
    return errors


def _git_root() -> Path | None:
    try:
        return task_scope.project_root()
    except (ValueError, OSError):
        return None


def _commit_exists(root: Path, ref: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        return False
    try:
        task_scope.git_bytes(root, "cat-file", "-e", f"{ref}^{{commit}}")
    except (subprocess.CalledProcessError, OSError):
        return False
    return True


def _is_ignored_artifact(path: Path, package: Path) -> bool:
    rel_parts = path.relative_to(package).parts
    if any(part.casefold() in IGNORED_ARTIFACT_DIRS for part in rel_parts[:-1]):
        return True
    name = path.name.casefold()
    return (
        name in IGNORED_ARTIFACT_FILES
        or name.startswith("._")
        or name.endswith(IGNORED_ARTIFACT_SUFFIXES)
    )


def claude_receipt_errors(
    receipt: Any, record: dict[str, Any], *, head: str, base: str
) -> list[str]:
    """Validate a Claude launch receipt's JSON structure and any recorded fields."""
    if not isinstance(receipt, dict) or not receipt:
        return ["Claude launch receipt must be a non-empty JSON object"]
    errors: list[str] = []
    if "role" in receipt and receipt["role"] != "reviewer":
        errors.append("Claude launch receipt role must be reviewer")
    if "agent" in receipt and receipt["agent"] != "claude":
        errors.append("Claude launch receipt agent mismatch")
    for key in ("head_sha", "head"):
        if key in receipt and receipt[key] != head:
            errors.append(f"Claude launch receipt {key} mismatch")
    for key in ("base_sha", "base"):
        if key in receipt and receipt[key] != base:
            errors.append(f"Claude launch receipt {key} mismatch")
    reviewer = record.get("reviewer") if isinstance(record.get("reviewer"), dict) else {}
    for key in ("model", "requested_model", "effective_model"):
        if key in receipt and receipt[key] != reviewer.get("requested_model"):
            errors.append(f"Claude launch receipt {key} mismatch")
    for key in ("session_id", "dispatch_id"):
        if key in receipt and receipt[key] != reviewer.get(key):
            errors.append(f"Claude launch receipt {key} mismatch")
    if "ok" in receipt and receipt["ok"] is not True:
        errors.append("Claude launch receipt indicates failure (ok is not true)")
    if "status" in receipt:
        status = receipt["status"]
        if (
            not isinstance(status, str)
            or not status.strip()
            or status.strip().casefold() in FAILED_RECEIPT_STATUSES
        ):
            errors.append("Claude launch receipt indicates a failed or incomplete status")
    if "state" in receipt:
        state = receipt["state"]
        if (
            not isinstance(state, str)
            or not state.strip()
            or state.strip().casefold() in FAILED_RECEIPT_STATES
        ):
            errors.append("Claude launch receipt indicates a failed or incomplete state")
    if "returncode" in receipt:
        rc = receipt["returncode"]
        if type(rc) is not int or rc != 0:
            errors.append("Claude launch receipt indicates non-zero returncode")
    if "reason" in receipt and receipt["reason"] == "grant_ended":
        errors.append("Claude launch receipt indicates grant ended")
    if "grant_ended" in receipt and receipt["grant_ended"] not in (None, False):
        errors.append("Claude launch receipt indicates grant ended")
    if "error" in receipt and receipt["error"] not in (None, False, ""):
        errors.append("Claude launch receipt contains an error")
    return errors


def gemini_receipt_errors(
    receipt: Any, record: dict[str, Any], *, head: str, base: str
) -> list[str]:
    """Validate a Gemini launch receipt's JSON structure and recorded fields."""
    if not isinstance(receipt, dict) or not receipt:
        return ["Gemini launch receipt must be a non-empty JSON object"]
    errors: list[str] = []
    if receipt.get("agent") != "gemini":
        errors.append("Gemini launch receipt agent mismatch")
    if receipt.get("role") != "reviewer":
        errors.append("Gemini launch receipt role must be reviewer")
    if receipt.get("ok") is not True:
        errors.append("Gemini launch receipt indicates failure (ok is not true)")
    rc = receipt.get("returncode")
    if type(rc) is not int or rc != 0:
        errors.append("Gemini launch receipt indicates non-zero returncode")
    if receipt.get("inputs_changed") != []:
        errors.append("Gemini launch receipt indicates modified review inputs")
    if "grant_ended" in receipt and receipt["grant_ended"] is not None:
        errors.append("Gemini launch receipt indicates grant ended")
    if "status" in receipt:
        status = receipt["status"]
        if (
            not isinstance(status, str)
            or not status.strip()
            or status.strip().casefold() in FAILED_RECEIPT_STATUSES
        ):
            errors.append("Gemini launch receipt indicates a failed or incomplete status")
    if receipt.get("head_sha") != head:
        errors.append("Gemini launch receipt head_sha mismatch")
    if receipt.get("base_sha") != base:
        errors.append("Gemini launch receipt base_sha mismatch")
    reviewer = record.get("reviewer") if isinstance(record.get("reviewer"), dict) else {}
    requested_model = reviewer.get("requested_model")
    if (
        not isinstance(requested_model, str)
        or not requested_model
        or receipt.get("model") != requested_model
    ):
        errors.append("Gemini launch receipt model mismatch")
    if (
        not isinstance(requested_model, str)
        or not requested_model
        or receipt.get("effective_model") != requested_model
    ):
        errors.append("Gemini launch receipt effective_model mismatch")
    if "session_models" in receipt and receipt["session_models"] != [requested_model]:
        errors.append("Gemini launch receipt session_models mismatch")
    qual_sha = receipt.get("qualification_sha256")
    if (
        not isinstance(qual_sha, str)
        or not re.fullmatch(r"[0-9a-f]{64}", qual_sha)
        or qual_sha != reviewer.get("qualification_sha256")
    ):
        errors.append("Gemini launch receipt qualification_sha256 mismatch")
    session_id = receipt.get("session_id")
    if (
        not isinstance(session_id, str)
        or not session_id.strip()
        or session_id != reviewer.get("session_id")
    ):
        errors.append("Gemini launch receipt session_id mismatch")
    if "dispatch_id" in receipt and receipt["dispatch_id"] != reviewer.get("dispatch_id"):
        errors.append("Gemini launch receipt dispatch_id mismatch")
    return errors


def sensitive_diff_errors(
    root: Path | None,
    *,
    base: str,
    head: str,
    expected_paths: set[str],
    reviewed_paths: set[str],
    extra_patterns: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Corroborate --sensitive-paths and sensitive_files_reviewed against git diff base..head."""
    errors: list[str] = []
    missing_reviewed = set(expected_paths - reviewed_paths)
    missing_supplied: set[str] = set()
    if root is not None and _commit_exists(root, base) and _commit_exists(root, head):
        patterns = task_scope.sensitive_patterns(extra_patterns)
        flags = ("--no-renames", "--no-ext-diff", "--no-textconv")
        changed = [
            p
            for p in task_scope.git_bytes(
                root, "diff", "--name-only", "-z", *flags, "--diff-filter=d", base, head
            )
            .decode("utf-8")
            .split("\0")
            if p
        ]
        deleted = [
            p
            for p in task_scope.git_bytes(
                root, "diff", "--name-only", "-z", *flags, "--diff-filter=D", base, head
            )
            .decode("utf-8")
            .split("\0")
            if p
        ]
        for path in changed:
            if task_scope.is_sensitive(path, patterns):
                if path not in expected_paths:
                    missing_supplied.add(path)
                if path not in reviewed_paths:
                    missing_reviewed.add(path)
        for path in deleted:
            if task_scope.is_sensitive(path, patterns):
                label = f"{path} (deleted)"
                if path not in expected_paths and label not in expected_paths:
                    missing_supplied.add(label)
                if path not in reviewed_paths and label not in reviewed_paths:
                    missing_reviewed.add(label)
    if missing_supplied:
        errors.append(
            "sensitive-paths omits changed sensitive files: " + ", ".join(sorted(missing_supplied))
        )
    if missing_reviewed:
        errors.append("sensitive files not reviewed: " + ", ".join(sorted(missing_reviewed)))
    return errors


def validator_problem(base: str) -> str | None:
    """A runtime inside the checkout (the kit's source, a vendored copy) is the branch's
    own code: it may validate only if every tracked file matches the reviewed base's copy."""
    package = Path(__file__).resolve().parent
    root = _git_root()
    if root is None or not package.is_relative_to(root):
        return None  # an installed runtime outside any checkout
    pkg_rel = package.relative_to(root).as_posix()
    if not isinstance(base, str) or not base or base.startswith("-"):
        return f"{pkg_rel} cannot be verified against the reviewed base; run the base's copy"
    try:
        raw = task_scope.git_bytes(root, "ls-tree", "-r", "--name-only", "-z", base, "--", pkg_rel)
    except (subprocess.CalledProcessError, OSError):
        return f"{pkg_rel} cannot be verified against the reviewed base; run the base's copy"
    tracked = sorted(p for p in raw.decode("utf-8").split("\0") if p)
    for relative in tracked:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            return (
                f"{relative} is missing from the checkout (differs from the reviewed base); "
                "run the base's copy"
            )
        try:
            committed = task_scope.git_bytes(root, "show", f"{base}:{relative}")
        except (subprocess.CalledProcessError, OSError):
            return f"{relative} differs from the reviewed base; run the base's copy"
        if committed != path.read_bytes():
            return f"{relative} differs from the reviewed base; run the base's copy"
    tracked_set = set(tracked)
    for path in sorted(package.rglob("*")):
        if _is_ignored_artifact(path, package):
            continue
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if relative not in tracked_set:
            return f"{relative} differs from the reviewed base; run the base's copy"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--policy",
        type=Path,
        help="A saved copy of the base's .agents/workflow.json; default: read it from --base",
    )
    parser.add_argument(
        "--offline-policy",
        action="store_true",
        help="Allow --policy without verifying it against --base in the current Git repository",
    )
    parser.add_argument("--record", required=True, type=Path)
    parser.add_argument("--head", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--launch-receipt", required=True, type=Path)
    parser.add_argument("--review-report", required=True, type=Path)
    parser.add_argument(
        "--sensitive-paths",
        required=True,
        type=Path,
        help="The reviewer brief's sensitive-paths.txt; each must be in sensitive_files_reviewed",
    )
    args = parser.parse_args()
    if args.offline_policy and not args.policy:
        parser.error("--offline-policy requires --policy")
    try:
        root = _git_root()
        base_policy_bytes: bytes | None = None
        if root is not None and _commit_exists(root, args.base):
            try:
                base_policy_bytes = task_scope.git_bytes(
                    root, "show", f"{args.base}:{task_scope.CONFIG}"
                )
            except (subprocess.CalledProcessError, OSError):
                base_policy_bytes = None
        if args.policy:
            data = args.policy.read_bytes()
            if (
                not args.offline_policy
                and base_policy_bytes is not None
                and data != base_policy_bytes
            ):
                print(
                    f"review-gate: BLOCKED (--policy does not match {task_scope.CONFIG} at --base)",
                    file=sys.stderr,
                )
                return 1
        else:
            data, _ = task_scope.base_config(task_scope.project_root(), args.base)
            base_policy_bytes = data
        config = task_scope.load_config(data)
        pinned = config["runtime"].get("version")
        if pinned != __version__:
            print(
                f"review-gate: BLOCKED (this is version {__version__}; the reviewed base pins "
                f"{pinned}; run the pinned version)",
                file=sys.stderr,
            )
            return 1
        problem = validator_problem(args.base)
        if problem:
            print(f"review-gate: BLOCKED (validator: {problem})", file=sys.stderr)
            return 1
        policy = task_scope.roles_policy(config)
        record = json.loads(args.record.read_text(encoding="utf-8"))
        errors = validate_review(
            record,
            policy,
            head=args.head,
            base=args.base,
            policy_digest=hashlib.sha256(data).hexdigest(),
        )
        if isinstance(record, dict):
            for field, path in (
                ("launch_receipt_sha256", args.launch_receipt),
                ("review_report_sha256", args.review_report),
            ):
                if (
                    not path.is_file()
                    or not path.stat().st_size
                    or record.get(field) != digest(path)
                ):
                    errors.append(f"missing or changed evidence: {field}")
            expected = {s for s in args.sensitive_paths.read_text(encoding="utf-8").splitlines() if s}
            raw_reviewed = record.get("sensitive_files_reviewed")
            reviewed_paths = (
                {s for s in raw_reviewed if isinstance(s, str)}
                if isinstance(raw_reviewed, list)
                else set()
            )
            extra_patterns: list[str] = list(config.get("sensitive_patterns", []))
            if base_policy_bytes is not None and base_policy_bytes != data:
                try:
                    base_cfg = task_scope.load_config(base_policy_bytes)
                    extra_patterns = list(base_cfg.get("sensitive_patterns", []))
                except (ValueError, KeyError, TypeError):
                    pass
            errors.extend(
                sensitive_diff_errors(
                    root,
                    base=args.base,
                    head=args.head,
                    expected_paths=expected,
                    reviewed_paths=reviewed_paths,
                    extra_patterns=extra_patterns,
                )
            )
            reviewer = record.get("reviewer") if isinstance(record.get("reviewer"), dict) else {}
            if (
                reviewer.get("agent") == "claude"
                and args.launch_receipt.is_file()
                and args.launch_receipt.stat().st_size
            ):
                try:
                    receipt = json.loads(args.launch_receipt.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    errors.append("Claude launch receipt is not valid JSON")
                else:
                    errors.extend(
                        claude_receipt_errors(receipt, record, head=args.head, base=args.base)
                    )
            elif reviewer.get("agent") == "codex":
                receipt = json.loads(args.launch_receipt.read_text(encoding="utf-8"))
                if (
                    not isinstance(receipt, dict)
                    or receipt.get("qualification_sha256") != reviewer.get("qualification_sha256")
                    or receipt.get("thread_id") != reviewer.get("session_id")
                    or receipt.get("thread_id") != reviewer.get("dispatch_id")
                    or receipt.get("session_models") != [reviewer.get("requested_model")]
                    or receipt.get("head") != args.head
                    or type(receipt.get("returncode")) is not int
                    or receipt.get("returncode") != 0
                    or "grant_ended" not in receipt
                    or receipt["grant_ended"] is not None
                    or receipt.get("inputs_changed") != []
                ):
                    errors.append("Codex record does not match its launch receipt")
            elif (
                reviewer.get("agent") == "gemini"
                and args.launch_receipt.is_file()
                and args.launch_receipt.stat().st_size
            ):
                try:
                    receipt = json.loads(args.launch_receipt.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    errors.append("Gemini launch receipt is not valid JSON")
                else:
                    errors.extend(
                        gemini_receipt_errors(receipt, record, head=args.head, base=args.base)
                    )
    except (OSError, ValueError, KeyError, TypeError):
        print("review-gate: BLOCKED (missing or invalid local evidence/policy)", file=sys.stderr)
        return 1
    if errors:
        for error in errors:
            print(f"review-gate: BLOCKED ({error})", file=sys.stderr)
        return 1
    print("review-gate: PASS (local workflow evidence; human merge remains required)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
