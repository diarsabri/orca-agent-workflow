#!/usr/bin/env python3
"""Deterministic fail-closed advisory routing and PR-ready human decision briefs.

Consumes revision-bound review evidence (`review.json`), review-gate validation errors,
isolated gate / host native-check results, and optional sandbox worker receipts
(`worker-receipt.json`) to route a change into one of three advisory outcomes:

- ``revise``: actionable blockers remain within the configured fix-round budget
- ``escalate``: fail-closed human decision required (missing/malformed evidence,
  policy/gate failures, exhausted retries, scope/permission changes, or ambiguity)
- ``ready_for_human_merge``: all checks and independent review passed with zero open
  blockers; human maintainer still owns the final merge decision.

This module is strictly advisory: it never launches agents, runs shell commands,
alters permissions, commits, pushes, or merges branches.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

BRIEF_VERSION = 1
VALID_ROUTES: tuple[str, ...] = ("revise", "escalate", "ready_for_human_merge")
VALID_GATE_STATUSES: tuple[str, ...] = ("passed", "failed", "skipped", "not_run")
VALID_HUMAN_DECISIONS: tuple[str, ...] = ("revise", "escalate", "merge", "reject")
_ACTIONABLE_VERDICTS: tuple[str, ...] = ("pass", "changes_requested")

_ROUTE_BADGES: dict[str, str] = {
    "revise": "REVISE",
    "escalate": "ESCALATE TO HUMAN",
    "ready_for_human_merge": "READY FOR HUMAN MERGE",
}


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _is_int(value: Any) -> bool:
    return type(value) is int


def _opt_str(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    return None


def _validate_str_list(
    value: Any,
    field_name: str,
    escalation_reasons: list[str],
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        escalation_reasons.append(f"Malformed {field_name}: expected a list of strings")
        return []
    return [item.strip() for item in value if item.strip()]


def _format_native_check_label(native_check: dict[str, Any], status_label: str) -> str:
    kind = _opt_str(native_check.get("kind")) or "native host check"
    scheme = _opt_str(native_check.get("scheme"))
    destination = _opt_str(native_check.get("destination"))
    details: list[str] = []
    if scheme:
        details.append(f"scheme={scheme}")
    if destination:
        details.append(f"destination={destination}")
    counts: list[str] = []
    if _is_int(native_check.get("passedTests")):
        counts.append(f"{native_check['passedTests']} passed")
    if _is_int(native_check.get("failedTests")):
        counts.append(f"{native_check['failedTests']} failed")
    if _is_int(native_check.get("skippedTests")) and native_check["skippedTests"] > 0:
        counts.append(f"{native_check['skippedTests']} skipped")
    head = f"{kind} ({', '.join(details)})" if details else kind
    suffix = f" [{', '.join(counts)}]" if counts else ""
    problem = _opt_str(native_check.get("problem")) or _opt_str(native_check.get("reason"))
    if problem:
        return f"{head}: {status_label}{suffix} ({problem})"
    return f"{head}: {status_label}{suffix}"


def _inspect_native_check(
    native_check: Any,
    *,
    head_sha: str | None,
    escalation_reasons: list[str],
    non_portable_checks: list[str],
) -> dict[str, Any] | None:
    if native_check is None:
        return None
    if not isinstance(native_check, dict):
        escalation_reasons.append("Malformed native_check in gate_details: expected an object")
        return None

    status_label = "unknown"
    passed = False
    problem_text = _opt_str(native_check.get("problem")) or _opt_str(native_check.get("reason"))
    if "passed" in native_check:
        raw_passed = native_check["passed"]
        if raw_passed is True:
            passed = True
            status_label = "passed"
        elif raw_passed is False:
            status_label = "failed"
            msg = f"Native host check failed: {problem_text}" if problem_text else "Native host check failed"
            escalation_reasons.append(msg)
        else:
            status_label = "invalid"
            escalation_reasons.append("Malformed native_check.passed: expected a boolean")
    elif "status" in native_check:
        raw_status = native_check["status"]
        if isinstance(raw_status, str) and raw_status.strip():
            status_label = raw_status.strip().lower()
            if status_label == "passed":
                passed = True
            else:
                detail = f" ({problem_text})" if problem_text else ""
                escalation_reasons.append(f"Native host check did not pass: status={status_label!r}{detail}")
        else:
            escalation_reasons.append("Malformed native_check.status: expected a non-empty string")
    else:
        escalation_reasons.append("Native host check is missing a 'passed' or 'status' field")

    if "failedTests" in native_check:
        failed_tests = native_check["failedTests"]
        if not _is_int(failed_tests) or failed_tests < 0:
            escalation_reasons.append("Malformed native_check.failedTests: expected a non-negative integer")
        elif failed_tests > 0:
            passed = False
            status_label = "failed"
            escalation_reasons.append(f"Native host check reported {failed_tests} failed test(s)")

    native_rev = _opt_str(native_check.get("revision"))
    if native_rev and head_sha and native_rev != head_sha:
        escalation_reasons.append(
            f"Native host check revision ({native_rev[:12]}) does not match reviewed head_sha ({head_sha[:12]})"
        )

    non_portable_checks.append(_format_native_check_label(native_check, status_label))

    return {
        "kind": _opt_str(native_check.get("kind")) or "host",
        "scheme": _opt_str(native_check.get("scheme")),
        "destination": _opt_str(native_check.get("destination")),
        "revision": native_rev,
        "status": status_label,
        "passed": passed,
        "totalTestCount": native_check.get("totalTestCount")
        if _is_int(native_check.get("totalTestCount"))
        else None,
        "passedTests": native_check.get("passedTests")
        if _is_int(native_check.get("passedTests"))
        else None,
        "failedTests": native_check.get("failedTests")
        if _is_int(native_check.get("failedTests"))
        else None,
        "skippedTests": native_check.get("skippedTests")
        if _is_int(native_check.get("skippedTests"))
        else None,
        "problem": problem_text,
    }


def _inspect_worker_receipt(
    worker_receipt: Any,
    *,
    has_review_record: bool,
    sensitive_files_reviewed: list[str],
    escalation_reasons: list[str],
) -> dict[str, Any] | None:
    if worker_receipt is None:
        return None
    if not isinstance(worker_receipt, dict):
        escalation_reasons.append("Malformed worker_receipt: expected an object")
        return None

    protected_paths: list[str] = []
    raw_paths = worker_receipt.get("protected_control_paths")
    if raw_paths is not None:
        protected_paths.extend(
            _validate_str_list(raw_paths, "worker_receipt.protected_control_paths", escalation_reasons)
        )

    raw_touched = worker_receipt.get("protected_control_touched")
    protected_touched = bool(protected_paths)
    if raw_touched is True:
        protected_touched = True
    elif raw_touched in (None, False):
        pass
    elif isinstance(raw_touched, (list, tuple, set)):
        touched_items: list[str] = []
        for item in raw_touched:
            if not isinstance(item, str):
                escalation_reasons.append(
                    "Malformed worker_receipt.protected_control_touched: entries must be strings"
                )
            elif item.strip():
                touched_items.append(item.strip())
        if touched_items:
            protected_touched = True
            protected_paths.extend(touched_items)
    elif isinstance(raw_touched, str):
        if raw_touched.strip():
            protected_touched = True
            protected_paths.append(raw_touched.strip())
    else:
        escalation_reasons.append(
            "Malformed worker_receipt.protected_control_touched: expected bool or list of paths"
        )

    protected_paths = _dedupe(protected_paths)
    if protected_touched:
        if protected_paths:
            escalation_reasons.append(
                "Worker touched protected workflow controls: " + ", ".join(protected_paths)
            )
        else:
            escalation_reasons.append("Worker receipt indicates protected workflow controls were touched")

    unapproved_sensitive = _validate_str_list(
        worker_receipt.get("unapproved_sensitive_paths"),
        "worker_receipt.unapproved_sensitive_paths",
        escalation_reasons,
    )
    if unapproved_sensitive:
        escalation_reasons.append(
            "Worker modified unapproved sensitive paths: " + ", ".join(unapproved_sensitive)
        )

    policy_violations = _validate_str_list(
        worker_receipt.get("policy_violations"),
        "worker_receipt.policy_violations",
        escalation_reasons,
    )
    if policy_violations:
        escalation_reasons.append(
            "Worker receipt reported policy violations: " + "; ".join(policy_violations)
        )

    worker_sensitive = _validate_str_list(
        worker_receipt.get("sensitive_paths"),
        "worker_receipt.sensitive_paths",
        escalation_reasons,
    )
    if worker_sensitive and has_review_record:
        reviewed_set = set(sensitive_files_reviewed)
        missing_sensitive = [
            path
            for path in worker_sensitive
            if path not in reviewed_set and f"{path} (deleted)" not in reviewed_set
        ]
        if missing_sensitive:
            escalation_reasons.append(
                "Worker touched sensitive paths missing from sensitive_files_reviewed: "
                + ", ".join(missing_sensitive)
            )

    if worker_receipt.get("timed_out") is True:
        escalation_reasons.append("Sandbox worker timed out before completing cleanly")

    worker_ok = worker_receipt.get("ok")
    if "ok" in worker_receipt and worker_ok is not True:
        error_detail = _opt_str(worker_receipt.get("error"))
        if error_detail:
            escalation_reasons.append(f"Sandbox worker receipt indicates failure: {error_detail}")
        else:
            escalation_reasons.append("Sandbox worker receipt indicates failure (ok is not true)")

    return {
        "agent": _opt_str(worker_receipt.get("agent")),
        "model": _opt_str(worker_receipt.get("model")),
        "confinement": _opt_str(worker_receipt.get("confinement")),
        "ok": worker_ok if isinstance(worker_ok, bool) else None,
        "protected_control_touched": protected_touched,
        "protected_control_paths": protected_paths,
        "sensitive_paths": worker_sensitive,
        "unapproved_sensitive_paths": unapproved_sensitive,
        "policy_violations": policy_violations,
        "error": _opt_str(worker_receipt.get("error")),
    }


def route_decision(
    review_record: dict[str, Any] | None,
    review_gate_errors: list[str] | None = None,
    gate_status: str = "passed",
    gate_details: dict[str, Any] | None = None,
    worker_receipt: dict[str, Any] | None = None,
    fix_round: int = 0,
    max_fix_rounds: int = 2,
    scope_expansion_requested: bool = False,
    permission_change_requested: bool = False,
    ambiguity_notes: list[str] | None = None,
    residual_risks: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministically route a reviewed revision into revise, escalate, or ready_for_human_merge.

    Fails closed to ``"escalate"`` whenever required evidence is missing, malformed,
    inconsistent, unverified, or requires a human authority decision.
    """
    escalation_reasons: list[str] = []

    # 1. Validate numeric fix-round inputs defensively.
    valid_rounds = True
    if not _is_int(fix_round) or fix_round < 0:
        escalation_reasons.append(f"Invalid fix_round value: {fix_round!r} (must be non-negative int)")
        valid_rounds = False
    if not _is_int(max_fix_rounds) or max_fix_rounds < 0:
        escalation_reasons.append(
            f"Invalid max_fix_rounds value: {max_fix_rounds!r} (must be non-negative int)"
        )
        valid_rounds = False

    # 2. Validate explicit human-authority escalation flags & notes.
    if not isinstance(scope_expansion_requested, bool):
        escalation_reasons.append("Malformed scope_expansion_requested flag: expected boolean")
    elif scope_expansion_requested:
        escalation_reasons.append("Scope expansion requested; human approval is required")

    if not isinstance(permission_change_requested, bool):
        escalation_reasons.append("Malformed permission_change_requested flag: expected boolean")
    elif permission_change_requested:
        escalation_reasons.append("Permission or boundary change requested; human approval is required")

    normalized_ambiguity = _validate_str_list(
        ambiguity_notes, "ambiguity_notes", escalation_reasons
    )
    for note in normalized_ambiguity:
        escalation_reasons.append(f"Unresolved ambiguity requires human decision: {note}")

    normalized_residual_risks = _validate_str_list(
        residual_risks, "residual_risks", escalation_reasons
    )

    normalized_gate_errors = _validate_str_list(
        review_gate_errors, "review_gate_errors", escalation_reasons
    )
    for err in normalized_gate_errors:
        escalation_reasons.append(f"Review-gate error: {err}")

    # 3. Validate review_record (review.json).
    head_sha: str | None = None
    base_sha: str | None = None
    repository: str | None = None
    verdict: str | None = None
    review_summary: str | None = None
    blocking_findings: list[dict[str, Any]] = []
    non_blocking_findings: list[dict[str, Any]] = []
    sensitive_files_reviewed: list[str] = []
    reviewer_info: dict[str, Any] = {
        "agent": None,
        "requested_model": None,
        "effective_model": None,
        "session_id": None,
        "dispatch_id": None,
        "fresh_session": None,
        "model_evidence": None,
    }

    has_review_record = isinstance(review_record, dict)
    if not has_review_record:
        escalation_reasons.append("Missing or malformed review record (review.json)")
    else:
        assert review_record is not None
        head_sha = _opt_str(review_record.get("head_sha"))
        base_sha = _opt_str(review_record.get("base_sha"))
        repository = _opt_str(review_record.get("repository"))
        review_summary = _opt_str(review_record.get("summary"))

        raw_verdict = review_record.get("verdict")
        if isinstance(raw_verdict, str) and raw_verdict.strip():
            verdict = raw_verdict.strip()
        if verdict not in _ACTIONABLE_VERDICTS:
            escalation_reasons.append(
                f"Review verdict is not passing or actionable: {raw_verdict!r}"
            )

        raw_reviewer = review_record.get("reviewer")
        if raw_reviewer is not None:
            if not isinstance(raw_reviewer, dict):
                escalation_reasons.append("Malformed reviewer block in review record")
            else:
                reviewer_info = {
                    "agent": _opt_str(raw_reviewer.get("agent")),
                    "requested_model": _opt_str(raw_reviewer.get("requested_model")),
                    "effective_model": _opt_str(raw_reviewer.get("effective_model")),
                    "session_id": _opt_str(raw_reviewer.get("session_id")),
                    "dispatch_id": _opt_str(raw_reviewer.get("dispatch_id")),
                    "fresh_session": raw_reviewer.get("fresh_session")
                    if isinstance(raw_reviewer.get("fresh_session"), bool)
                    else None,
                    "model_evidence": _opt_str(raw_reviewer.get("model_evidence")),
                }

        if "sensitive_files_reviewed" in review_record:
            sensitive_files_reviewed = _validate_str_list(
                review_record.get("sensitive_files_reviewed"),
                "review_record.sensitive_files_reviewed",
                escalation_reasons,
            )

        if "findings" in review_record:
            raw_findings = review_record.get("findings")
            if not isinstance(raw_findings, list):
                escalation_reasons.append("Malformed findings in review record: expected a list")
            else:
                for item in raw_findings:
                    if not isinstance(item, dict) or not isinstance(item.get("blocking"), bool):
                        escalation_reasons.append(
                            "Malformed finding entry in review record: expected object with boolean 'blocking'"
                        )
                        continue
                    finding_copy = dict(item)
                    if item["blocking"] and item.get("status") != "resolved":
                        blocking_findings.append(finding_copy)
                    else:
                        non_blocking_findings.append(finding_copy)

        if verdict == "pass" and blocking_findings:
            escalation_reasons.append(
                f"Inconsistent review record: verdict is 'pass' but {len(blocking_findings)} "
                "open blocking finding(s) remain"
            )

        if verdict == "pass" and "coverage" in review_record:
            raw_coverage = review_record.get("coverage")
            if not isinstance(raw_coverage, dict):
                escalation_reasons.append("Malformed coverage block in review record")
            else:
                for cov_field in ("complete_diff", "acceptance_criteria", "test_evidence"):
                    if cov_field in raw_coverage and raw_coverage.get(cov_field) is not True:
                        escalation_reasons.append(
                            f"Incomplete review coverage on passing verdict: {cov_field}"
                        )

    # 4. Validate gate_status and gate_details (including skipped checks and native_check).
    normalized_gate_status = gate_status.strip() if isinstance(gate_status, str) else ""
    if normalized_gate_status not in ("passed", "failed"):
        if normalized_gate_status == "skipped":
            escalation_reasons.append("Gate checks were skipped; verification is required before proceeding")
        elif normalized_gate_status == "not_run":
            escalation_reasons.append("Gate checks have not been run; verification is required before proceeding")
        else:
            escalation_reasons.append(f"Unexpected or invalid gate status: {gate_status!r}")

    checks_run: list[str] = []
    failed_checks: list[str] = []
    skipped_checks: list[str] = []
    non_portable_checks: list[str] = []
    native_check_summary: dict[str, Any] | None = None

    if gate_details is not None:
        if not isinstance(gate_details, dict):
            escalation_reasons.append("Malformed gate_details: expected an object")
        else:
            if "status" in gate_details and gate_details["status"] is not None:
                detail_status = gate_details["status"]
                if not isinstance(detail_status, str) or detail_status.strip() != normalized_gate_status:
                    escalation_reasons.append(
                        f"Gate status mismatch: gate_status={gate_status!r} vs "
                        f"gate_details.status={detail_status!r}"
                    )
            checks_run = _validate_str_list(
                gate_details.get("checks_run"), "gate_details.checks_run", escalation_reasons
            )
            failed_checks = _validate_str_list(
                gate_details.get("failed_checks"), "gate_details.failed_checks", escalation_reasons
            )
            skipped_checks = _validate_str_list(
                gate_details.get("skipped_checks"), "gate_details.skipped_checks", escalation_reasons
            )
            non_portable_checks = _validate_str_list(
                gate_details.get("non_portable_checks"),
                "gate_details.non_portable_checks",
                escalation_reasons,
            )
            if skipped_checks:
                escalation_reasons.append(
                    "Required gate checks were skipped: " + ", ".join(skipped_checks)
                )
            if failed_checks and normalized_gate_status == "passed":
                escalation_reasons.append(
                    "Inconsistent gate evidence: gate_status is 'passed' but failed_checks is non-empty"
                )
            native_check_summary = _inspect_native_check(
                gate_details.get("native_check"),
                head_sha=head_sha,
                escalation_reasons=escalation_reasons,
                non_portable_checks=non_portable_checks,
            )

    # 5. Validate optional sandbox worker receipt.
    worker_summary = _inspect_worker_receipt(
        worker_receipt,
        has_review_record=has_review_record,
        sensitive_files_reviewed=sensitive_files_reviewed,
        escalation_reasons=escalation_reasons,
    )

    # 6. Check fix-round exhaustion for failed gates or changes_requested verdicts.
    if valid_rounds:
        if normalized_gate_status == "failed" and fix_round >= max_fix_rounds:
            escalation_reasons.append(
                f"Gate checks failed and fix rounds are exhausted ({fix_round}/{max_fix_rounds})"
            )
        if verdict == "changes_requested" and fix_round >= max_fix_rounds:
            escalation_reasons.append(
                f"Reviewer requested changes and fix rounds are exhausted ({fix_round}/{max_fix_rounds})"
            )

    escalation_reasons = _dedupe(escalation_reasons)
    remaining_fix_rounds = max(0, max_fix_rounds - fix_round) if valid_rounds else 0
    next_fix_round: int | None = None

    # 7. Resolve final route (fail-closed: escalate always wins).
    if escalation_reasons:
        route = "escalate"
        reasons = escalation_reasons
        next_action = (
            "Escalate to the human maintainer to resolve the listed blockers/policy questions "
            "before making further automated changes or merging."
        )
    elif (verdict == "changes_requested" or normalized_gate_status == "failed") and (
        valid_rounds and fix_round < max_fix_rounds
    ):
        route = "revise"
        next_fix_round = fix_round + 1
        reasons = []
        if verdict == "changes_requested":
            if blocking_findings:
                reasons.append(
                    f"Reviewer requested changes with {len(blocking_findings)} open blocking "
                    f"finding(s) (fix round {fix_round}/{max_fix_rounds})"
                )
            else:
                detail = f": {review_summary}" if review_summary else ""
                reasons.append(
                    f"Reviewer requested changes (fix round {fix_round}/{max_fix_rounds}){detail}"
                )
        if normalized_gate_status == "failed":
            if failed_checks:
                reasons.append("Gate checks failed: " + ", ".join(failed_checks))
            else:
                reasons.append(
                    f"Gate checks failed (fix round {fix_round}/{max_fix_rounds})"
                )
        next_action = (
            f"Run fix round {next_fix_round} of {max_fix_rounds} within the approved scope "
            "to resolve all open blocking findings and failed checks, then re-run checks and "
            "obtain a fresh independent review."
        )
    elif (
        verdict == "pass"
        and normalized_gate_status == "passed"
        and not blocking_findings
        and not normalized_gate_errors
    ):
        route = "ready_for_human_merge"
        reasons = [
            "Independent review passed with zero open blocking findings",
            "Required gate checks passed",
            "Review-gate validation reported zero errors",
        ]
        if sensitive_files_reviewed:
            reasons.append(
                f"Reviewed {len(sensitive_files_reviewed)} changed sensitive file(s)"
            )
        next_action = (
            "Present this decision brief and verified revision to the human maintainer for the "
            "final merge decision (merging is never performed automatically)."
        )
    else:
        route = "escalate"
        reasons = ["Fail-closed escalation: inputs did not satisfy ready_for_human_merge or revise criteria"]
        next_action = (
            "Escalate to the human maintainer to inspect the incomplete or inconsistent evidence."
        )

    return {
        "version": BRIEF_VERSION,
        "route": route,
        "advisory_only": True,
        "reasons": reasons,
        "next_action": next_action,
        "revision": {
            "head_sha": head_sha,
            "base_sha": base_sha,
            "repository": repository,
        },
        "fix_round": fix_round if valid_rounds else None,
        "max_fix_rounds": max_fix_rounds if valid_rounds else None,
        "next_fix_round": next_fix_round,
        "remaining_fix_rounds": remaining_fix_rounds,
        "verdict": verdict,
        "review_summary": review_summary,
        "blocking_findings": blocking_findings,
        "non_blocking_findings": non_blocking_findings,
        "sensitive_files_reviewed": sensitive_files_reviewed,
        "review_gate_errors": normalized_gate_errors,
        "checks": {
            "gate_status": gate_status if isinstance(gate_status, str) else repr(gate_status),
            "checks_run": checks_run,
            "failed_checks": failed_checks,
            "skipped_checks": skipped_checks,
            "native_check": native_check_summary,
            "non_portable_checks": _dedupe(non_portable_checks),
        },
        "reviewer": reviewer_info,
        "worker": worker_summary,
        "escalation_context": {
            "scope_expansion_requested": scope_expansion_requested
            if isinstance(scope_expansion_requested, bool)
            else None,
            "permission_change_requested": permission_change_requested
            if isinstance(permission_change_requested, bool)
            else None,
            "ambiguity_notes": normalized_ambiguity,
        },
        "residual_risks": normalized_residual_risks,
    }


def _format_finding_line(finding: dict[str, Any]) -> str:
    fid = finding.get("id") or "?"
    severity = finding.get("severity") or "unknown"
    path = finding.get("path") or ""
    line = finding.get("line")
    location = f"{path}:{line}" if path and line is not None else path
    status = finding.get("status") or "open"
    problem = (
        finding.get("problem")
        or finding.get("description")
        or finding.get("message")
        or finding.get("summary")
        or "(no description)"
    )
    loc_part = f" `{location}`" if location else ""
    return f"- `[{fid}]` (**{severity}**, status: `{status}`){loc_part}: {problem}"


def render_markdown(brief: dict[str, Any]) -> str:
    """Render a structured decision brief dict into PR-ready Markdown."""
    route = brief.get("route") if isinstance(brief, dict) else None
    if route not in _ROUTE_BADGES:
        route = "escalate"
    badge = _ROUTE_BADGES[route]

    revision = brief.get("revision") if isinstance(brief.get("revision"), dict) else {}
    head_sha = revision.get("head_sha") or "(unknown)"
    base_sha = revision.get("base_sha") or "(unknown)"
    repository = revision.get("repository") or "(unknown)"

    fix_round = brief.get("fix_round")
    max_fix_rounds = brief.get("max_fix_rounds")
    next_fix_round = brief.get("next_fix_round")
    remaining_fix_rounds = brief.get("remaining_fix_rounds")

    checks = brief.get("checks") if isinstance(brief.get("checks"), dict) else {}
    reviewer = brief.get("reviewer") if isinstance(brief.get("reviewer"), dict) else {}
    worker = brief.get("worker") if isinstance(brief.get("worker"), dict) else None
    esc_ctx = (
        brief.get("escalation_context")
        if isinstance(brief.get("escalation_context"), dict)
        else {}
    )

    lines: list[str] = [
        f"# Decision Brief: {badge}",
        "",
        "> **Advisory only:** This routing brief never merges, pushes, or changes permissions. "
        "The human maintainer owns the final decision and merge.",
        "",
        "## Overview",
        f"- **Route:** `{route}` (`{badge}`)",
        f"- **Repository:** `{repository}`",
        f"- **Base SHA:** `{base_sha}`",
        f"- **Head SHA:** `{head_sha}`",
        f"- **Review Verdict:** `{brief.get('verdict') or '(missing)'}`",
        f"- **Gate Status:** `{checks.get('gate_status') or '(unknown)'}`",
    ]
    if fix_round is not None and max_fix_rounds is not None:
        round_text = f"`{fix_round} / {max_fix_rounds}`"
        if next_fix_round is not None:
            round_text += f" (next: round `{next_fix_round}`, `{remaining_fix_rounds}` remaining in budget)"
        else:
            round_text += f" (`{remaining_fix_rounds}` remaining in budget)"
        lines.append(f"- **Fix Rounds:** {round_text}")

    lines.extend(["", "## Why This Route Was Chosen"])
    reasons = brief.get("reasons") if isinstance(brief.get("reasons"), list) else []
    if reasons:
        lines.extend(f"- {reason}" for reason in reasons)
    else:
        lines.append("- (no reasons recorded)")

    lines.extend(
        [
            "",
            "## Next Action",
            brief.get("next_action") or "Inspect evidence and decide next steps manually.",
        ]
    )

    blocking = brief.get("blocking_findings") if isinstance(brief.get("blocking_findings"), list) else []
    failed_checks = checks.get("failed_checks") if isinstance(checks.get("failed_checks"), list) else []
    if blocking or failed_checks or route == "revise":
        lines.extend(["", "## Actionable Blockers"])
        if blocking:
            lines.extend(_format_finding_line(f) for f in blocking if isinstance(f, dict))
        if failed_checks:
            lines.extend(f"- **Failed check:** `{chk}`" for chk in failed_checks)
        if not blocking and not failed_checks:
            lines.append("- (none listed)")

    gate_errors = (
        brief.get("review_gate_errors") if isinstance(brief.get("review_gate_errors"), list) else []
    )
    ambiguity = (
        esc_ctx.get("ambiguity_notes") if isinstance(esc_ctx.get("ambiguity_notes"), list) else []
    )
    scope_exp = esc_ctx.get("scope_expansion_requested") is True
    perm_chg = esc_ctx.get("permission_change_requested") is True
    protected_hit = bool(worker and worker.get("protected_control_touched"))

    if route == "escalate" or gate_errors or ambiguity or scope_exp or perm_chg or protected_hit:
        lines.extend(["", "## Human Decision Points"])
        points: list[str] = []
        if scope_exp:
            points.append("- **Scope expansion requested:** approve an updated spec or reject out-of-scope changes.")
        if perm_chg:
            points.append("- **Permission/boundary change requested:** review and explicitly approve or deny.")
        for note in ambiguity:
            points.append(f"- **Ambiguity:** {note}")
        for err in gate_errors:
            points.append(f"- **Review-gate error:** {err}")
        if protected_hit and worker is not None:
            paths = worker.get("protected_control_paths") or []
            detail = ", ".join(f"`{p}`" for p in paths) if paths else "protected workflow controls"
            points.append(f"- **Protected controls touched:** {detail}")
        if not points:
            points.append("- Review the escalation reasons above and decide whether to revise, re-verify, or reject.")
        lines.extend(points)

    lines.extend(["", "## Checks & Verification Provenance"])
    lines.append(f"- **Isolated Gate Status:** `{checks.get('gate_status') or '(unknown)'}`")
    checks_run = checks.get("checks_run") if isinstance(checks.get("checks_run"), list) else []
    if checks_run:
        lines.append("- **Checks Run:** " + ", ".join(f"`{c}`" for c in checks_run))
    else:
        lines.append("- **Checks Run:** (not itemized)")
    skipped_checks = checks.get("skipped_checks") if isinstance(checks.get("skipped_checks"), list) else []
    if skipped_checks:
        lines.append("- **Skipped Checks:** " + ", ".join(f"`{c}`" for c in skipped_checks))
    non_portable = (
        checks.get("non_portable_checks")
        if isinstance(checks.get("non_portable_checks"), list)
        else []
    )
    if non_portable:
        lines.append("- **Non-Portable / Host Checks:**")
        lines.extend(f"  - {entry}" for entry in non_portable)

    lines.extend(["", "## Reviewer Provenance"])
    agent = reviewer.get("agent") or "(unknown)"
    eff_model = reviewer.get("effective_model") or reviewer.get("requested_model") or "(unknown)"
    req_model = reviewer.get("requested_model")
    model_display = f"`{eff_model}`"
    if req_model and req_model != eff_model:
        model_display += f" (requested: `{req_model}`)"
    lines.append(f"- **Reviewer:** `{agent}` ({model_display})")
    if reviewer.get("session_id") or reviewer.get("dispatch_id"):
        lines.append(
            f"- **Session / Dispatch:** `{reviewer.get('session_id') or '(none)'}` / "
            f"`{reviewer.get('dispatch_id') or '(none)'}`"
        )
    if reviewer.get("model_evidence"):
        lines.append(f"- **Model Evidence:** `{reviewer['model_evidence']}`")
    if brief.get("review_summary"):
        lines.append(f"- **Review Summary:** {brief['review_summary']}")

    lines.extend(["", "## Sensitive Files Reviewed"])
    sensitive = (
        brief.get("sensitive_files_reviewed")
        if isinstance(brief.get("sensitive_files_reviewed"), list)
        else []
    )
    if sensitive:
        lines.extend(f"- `{path}`" for path in sensitive)
    else:
        lines.append("- (none)")

    lines.extend(["", "## Residual Risks"])
    risks = brief.get("residual_risks") if isinstance(brief.get("residual_risks"), list) else []
    if risks:
        lines.extend(f"- {risk}" for risk in risks)
    else:
        lines.append("- (none recorded)")

    return "\n".join(lines) + "\n"


def decision_agrees(advised_route: str, human_decision: str) -> bool:
    """Return True when the human maintainer's decision matches the advisory route."""
    if advised_route == "ready_for_human_merge":
        return human_decision == "merge"
    if advised_route == "revise":
        return human_decision == "revise"
    if advised_route == "escalate":
        return human_decision in ("escalate", "reject")
    return False


def is_missed_escalation(advised_route: str, human_decision: str) -> bool:
    """True when advisory did not escalate (ready_for_human_merge or revise) but human escalated/rejected."""
    return advised_route in ("ready_for_human_merge", "revise") and human_decision in (
        "escalate",
        "reject",
    )


def append_outcome(
    history_path: Path,
    *,
    head_sha: str | None,
    advised_route: str,
    human_decision: str,
    notes: str = "",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append one compact JSONL outcome entry to a local advisory history file."""
    if advised_route not in VALID_ROUTES:
        allowed = ", ".join(VALID_ROUTES)
        raise ValueError(f"Invalid advised_route {advised_route!r}; expected one of: {allowed}")
    if human_decision not in VALID_HUMAN_DECISIONS:
        allowed = ", ".join(VALID_HUMAN_DECISIONS)
        raise ValueError(f"Invalid human_decision {human_decision!r}; expected one of: {allowed}")
    if not isinstance(notes, str):
        raise ValueError("notes must be a string")

    ts = (
        timestamp
        if isinstance(timestamp, str) and timestamp.strip()
        else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    entry: dict[str, Any] = {
        "timestamp": ts,
        "head_sha": head_sha.strip() if isinstance(head_sha, str) else "",
        "advised_route": advised_route,
        "human_decision": human_decision,
        "agreed": decision_agrees(advised_route, human_decision),
        "notes": notes.strip(),
    }
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def summarize_history(history_path: Path) -> dict[str, Any]:
    """Compute advisory calibration metrics from a local JSONL outcome history file."""
    by_advised: dict[str, int] = {route: 0 for route in VALID_ROUTES}
    by_human: dict[str, int] = {decision: 0 for decision in VALID_HUMAN_DECISIONS}
    total = 0
    agreed_count = 0
    interventions = 0
    escalations = 0
    missed_escalations = 0

    if history_path.is_file():
        raw_text = history_path.read_text(encoding="utf-8")
        for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed JSONL at {history_path}:{line_no}: {exc}") from exc
            if not isinstance(entry, dict):
                raise ValueError(f"Malformed JSONL entry at {history_path}:{line_no}: expected object")
            advised = entry.get("advised_route")
            human = entry.get("human_decision")
            if advised not in VALID_ROUTES:
                raise ValueError(
                    f"Invalid advised_route {advised!r} at {history_path}:{line_no}"
                )
            if human not in VALID_HUMAN_DECISIONS:
                raise ValueError(
                    f"Invalid human_decision {human!r} at {history_path}:{line_no}"
                )

            agreed = entry.get("agreed")
            if not isinstance(agreed, bool):
                agreed = decision_agrees(advised, human)

            total += 1
            by_advised[advised] += 1
            by_human[human] += 1
            if agreed:
                agreed_count += 1
            else:
                interventions += 1
            if advised == "escalate":
                escalations += 1
            if is_missed_escalation(advised, human):
                missed_escalations += 1

    agreement_rate = round(agreed_count / total, 4) if total > 0 else 0.0
    return {
        "total": total,
        "agreed": agreed_count,
        "agreement_rate": agreement_rate,
        "interventions": interventions,
        "escalations": escalations,
        "missed_escalations": missed_escalations,
        "by_advised_route": by_advised,
        "by_human_decision": by_human,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    target: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".brief-",
            delete=False,
            newline="\n",
        ) as handle:
            target = Path(handle.name)
            handle.write(text)
        target.replace(path)
    except Exception:
        if target is not None:
            target.unlink(missing_ok=True)
        raise


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"{label} file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read {label} JSON ({path}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{label} JSON must be an object: {path}")
    return raw


def _format_history_summary(summary: dict[str, Any]) -> str:
    rate_pct = f"{summary['agreement_rate'] * 100:.1f}%"
    lines = [
        "# Advisory Routing History Summary",
        "",
        f"- **Total Decisions:** {summary['total']}",
        f"- **Agreed:** {summary['agreed']} ({rate_pct})",
        f"- **Interventions:** {summary['interventions']}",
        f"- **Advised Escalations:** {summary['escalations']}",
        f"- **Missed Escalations:** {summary['missed_escalations']}",
    ]
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate a deterministic fail-closed advisory routing brief from review.json, "
            "gate results, and optional sandbox worker receipts."
        )
    )
    parser.add_argument(
        "--review",
        type=Path,
        help="Path to revision-bound review.json",
    )
    parser.add_argument(
        "--gate-status",
        choices=list(VALID_GATE_STATUSES),
        default=None,
        help="Isolated gate outcome (default: gate_details.status if present, else 'passed')",
    )
    parser.add_argument(
        "--gate-json",
        type=Path,
        help="Optional JSON file with structured gate/native-check details",
    )
    parser.add_argument(
        "--worker-receipt",
        type=Path,
        help="Optional path to sandbox worker-receipt.json",
    )
    parser.add_argument(
        "--gate-error",
        action="append",
        default=[],
        help="Review-gate validation error message (repeatable)",
    )
    parser.add_argument(
        "--fix-round",
        type=int,
        default=0,
        help="Completed fix rounds so far (default: 0)",
    )
    parser.add_argument(
        "--max-fix-rounds",
        type=int,
        default=2,
        help="Maximum allowed fix rounds before escalation (default: 2)",
    )
    parser.add_argument(
        "--scope-expansion",
        action="store_true",
        help="Flag that completing this task requires expanding the approved scope",
    )
    parser.add_argument(
        "--permission-change",
        action="store_true",
        help="Flag that completing this task requires a permission or boundary change",
    )
    parser.add_argument(
        "--ambiguity",
        action="append",
        default=[],
        help="Unresolved requirement/design ambiguity requiring human input (repeatable)",
    )
    parser.add_argument(
        "--residual-risk",
        action="append",
        default=[],
        help="Residual risk or limitation to surface for the human maintainer (repeatable)",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        help="Optional path to write the structured JSON decision brief",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        help="Optional path to write the PR-ready Markdown decision brief",
    )
    parser.add_argument(
        "--history",
        type=Path,
        help="Optional local JSONL file for tracking advisory vs. human outcomes",
    )
    parser.add_argument(
        "--human-decision",
        choices=list(VALID_HUMAN_DECISIONS),
        help="Record the human maintainer's decision to --history",
    )
    parser.add_argument(
        "--human-notes",
        default="",
        help="Optional notes recorded alongside --human-decision in --history",
    )
    parser.add_argument(
        "--summarize-history",
        action="store_true",
        help="Output calibration metrics from --history (can be used without --review)",
    )
    parser.add_argument(
        "--fail-unless-ready",
        action="store_true",
        help="Exit 1 unless the routed outcome is ready_for_human_merge",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON to stdout instead of Markdown",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1

    try:
        if args.summarize_history and args.review is None:
            if args.history is None:
                raise ValueError("--summarize-history requires --history <jsonl>")
            summary = summarize_history(args.history)
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                print(_format_history_summary(summary), end="")
            return 0

        if args.review is None:
            raise ValueError("--review <review.json> is required")
        if args.fix_round < 0:
            raise ValueError("--fix-round must be a non-negative integer")
        if args.max_fix_rounds < 0:
            raise ValueError("--max-fix-rounds must be a non-negative integer")
        if args.human_decision is not None and args.history is None:
            raise ValueError("--human-decision requires --history <jsonl>")
        if args.summarize_history and args.history is None:
            raise ValueError("--summarize-history requires --history <jsonl>")

        review_record = _load_json_object(args.review, "review")
        gate_details = (
            _load_json_object(args.gate_json, "gate") if args.gate_json is not None else None
        )
        worker_receipt = (
            _load_json_object(args.worker_receipt, "worker-receipt")
            if args.worker_receipt is not None
            else None
        )

        if args.gate_status is not None:
            effective_gate_status = args.gate_status
        elif gate_details is not None and isinstance(gate_details.get("status"), str):
            effective_gate_status = gate_details["status"]
        else:
            effective_gate_status = "passed"

        brief = route_decision(
            review_record,
            review_gate_errors=args.gate_error or None,
            gate_status=effective_gate_status,
            gate_details=gate_details,
            worker_receipt=worker_receipt,
            fix_round=args.fix_round,
            max_fix_rounds=args.max_fix_rounds,
            scope_expansion_requested=args.scope_expansion,
            permission_change_requested=args.permission_change,
            ambiguity_notes=args.ambiguity or None,
            residual_risks=args.residual_risk or None,
        )
        markdown = render_markdown(brief)

        if args.out_json is not None:
            _atomic_write_text(args.out_json, json.dumps(brief, indent=2) + "\n")
        if args.out_md is not None:
            _atomic_write_text(args.out_md, markdown)

        if args.human_decision is not None:
            assert args.history is not None
            append_outcome(
                args.history,
                head_sha=brief["revision"]["head_sha"],
                advised_route=brief["route"],
                human_decision=args.human_decision,
                notes=args.human_notes,
            )

        if args.summarize_history:
            assert args.history is not None
            summary = summarize_history(args.history)
            if args.json:
                print(json.dumps({"brief": brief, "history_summary": summary}, indent=2))
            else:
                print(markdown + "\n" + _format_history_summary(summary), end="")
        elif args.json:
            print(json.dumps(brief, indent=2))
        else:
            print(markdown, end="")

        if args.fail_unless_ready and brief["route"] != "ready_for_human_merge":
            return 1
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        print(f"decision-brief: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
