"""Deterministic fail-closed advisory routing, Markdown briefs, history tracking, and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))
from orca_agent_workflow import decision_brief  # noqa: E402

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
OTHER_SHA = "c" * 40


def _sample_review(
    *,
    verdict: str = "pass",
    findings: list[dict[str, Any]] | None = None,
    sensitive_files_reviewed: list[str] | None = None,
    coverage: dict[str, Any] | None = None,
    summary: str = "Complete diff reviewed against acceptance criteria.",
) -> dict[str, Any]:
    return {
        "version": 1,
        "repository": "example/project",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "policy_sha256": "0" * 64,
        "planner": {"agent": "claude", "model": "claude-opus-5-5"},
        "implementation_authorship": "agent",
        "implementer_session_id": "impl-session-001",
        "reviewer": {
            "agent": "codex",
            "requested_model": "gpt-6.1-sol",
            "effective_model": "gpt-6.1-sol",
            "session_id": "reviewer-session-001",
            "dispatch_id": "reviewer-dispatch-001",
            "fresh_session": True,
            "model_evidence": "codex-session-turn-context",
            "qualification_sha256": "1" * 64,
        },
        "coverage": (
            coverage
            if coverage is not None
            else {
                "complete_diff": True,
                "acceptance_criteria": True,
                "test_evidence": True,
            }
        ),
        "verdict": verdict,
        "findings": findings if findings is not None else [],
        "sensitive_files_reviewed": (
            sensitive_files_reviewed if sensitive_files_reviewed is not None else []
        ),
        "launch_receipt_sha256": "2" * 64,
        "review_report_sha256": "3" * 64,
        "summary": summary,
    }


def _sample_worker_receipt(
    *,
    ok: bool = True,
    protected_control_touched: Any = False,
    protected_control_paths: list[str] | None = None,
    sensitive_paths: list[str] | None = None,
    unapproved_sensitive_paths: list[str] | None = None,
    policy_violations: list[str] | None = None,
    timed_out: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "confinement": "worktree-sandbox",
        "agent": "codex",
        "model": "gpt-6.1-sol",
        "spec": "specs/feature.md",
        "base_sha": BASE_SHA,
        "head_sha": BASE_SHA,
        "changed_paths": ["src/app.py"],
        "sensitive_paths": sensitive_paths if sensitive_paths is not None else [],
        "unapproved_sensitive_paths": (
            unapproved_sensitive_paths if unapproved_sensitive_paths is not None else []
        ),
        "protected_control_touched": protected_control_touched,
        "protected_control_paths": (
            protected_control_paths if protected_control_paths is not None else []
        ),
        "policy_violations": policy_violations if policy_violations is not None else [],
        "returncode": 0 if ok else 1,
        "timed_out": timed_out,
        "ok": ok,
        "error": error,
    }


def _sample_native_check(
    *,
    passed: bool = True,
    revision: str = HEAD_SHA,
    failed_tests: int = 0,
    skipped_tests: int = 0,
    problem: str | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "kind": "macOS host",
        "scheme": "ExampleApp",
        "destination": "platform=macOS",
        "passed": passed,
        "revision": revision,
        "totalTestCount": 10,
        "passedTests": 10 - failed_tests - skipped_tests,
        "failedTests": failed_tests,
        "skippedTests": skipped_tests,
    }
    if problem is not None:
        report["problem"] = problem
    return report


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = decision_brief.main(argv)
    return code, out.getvalue(), err.getvalue()


class RouteDecisionTests(unittest.TestCase):
    def test_ready_for_human_merge_with_full_provenance(self) -> None:
        findings = [
            {
                "id": "F1",
                "severity": "medium",
                "path": "src/app.py",
                "line": 14,
                "blocking": True,
                "status": "resolved",
                "problem": "Earlier validation edge case now fixed.",
            },
            {
                "id": "F2",
                "severity": "low",
                "path": "src/app.py",
                "line": 40,
                "blocking": False,
                "status": "open",
                "problem": "Optional docstring polish.",
            },
        ]
        review = _sample_review(
            verdict="pass",
            findings=findings,
            sensitive_files_reviewed=["pyproject.toml"],
        )
        gate_details = {
            "status": "passed",
            "checks_run": ["python3 -m unittest discover -s tests -q", "python3 scripts/check_docs.py"],
            "skipped_checks": [],
            "native_check": _sample_native_check(passed=True),
        }
        worker = _sample_worker_receipt(ok=True, sensitive_paths=["pyproject.toml"])

        brief = decision_brief.route_decision(
            review,
            review_gate_errors=[],
            gate_status="passed",
            gate_details=gate_details,
            worker_receipt=worker,
            fix_round=1,
            max_fix_rounds=2,
            residual_risks=["macOS host check ran outside Linux gate container"],
        )

        self.assertEqual(brief["version"], 1)
        self.assertEqual(brief["route"], "ready_for_human_merge")
        self.assertIn(brief["route"], decision_brief.VALID_ROUTES)
        self.assertTrue(brief["advisory_only"])
        self.assertEqual(brief["revision"]["head_sha"], HEAD_SHA)
        self.assertEqual(brief["revision"]["base_sha"], BASE_SHA)
        self.assertEqual(brief["revision"]["repository"], "example/project")
        self.assertEqual(brief["reviewer"]["agent"], "codex")
        self.assertEqual(brief["reviewer"]["effective_model"], "gpt-6.1-sol")
        self.assertEqual(brief["blocking_findings"], [])
        self.assertEqual(len(brief["non_blocking_findings"]), 2)
        self.assertEqual(brief["sensitive_files_reviewed"], ["pyproject.toml"])
        self.assertEqual(brief["checks"]["gate_status"], "passed")
        self.assertEqual(len(brief["checks"]["checks_run"]), 2)
        self.assertEqual(len(brief["checks"]["non_portable_checks"]), 1)
        self.assertIn("macOS host", brief["checks"]["non_portable_checks"][0])
        self.assertEqual(brief["residual_risks"], ["macOS host check ran outside Linux gate container"])
        self.assertIsNone(brief["next_fix_round"])
        self.assertEqual(brief["remaining_fix_rounds"], 1)
        self.assertIn("human maintainer", brief["next_action"].lower())
        self.assertIn("never", brief["next_action"].lower())

    def test_revise_on_changes_requested_within_fix_budget(self) -> None:
        blocking = [
            {
                "id": "F1",
                "severity": "high",
                "path": "src/parser.py",
                "line": 27,
                "blocking": True,
                "status": "open",
                "problem": "Does not reject malformed UTF-8 sequences.",
            }
        ]
        review = _sample_review(verdict="changes_requested", findings=blocking)

        brief = decision_brief.route_decision(
            review,
            gate_status="passed",
            fix_round=0,
            max_fix_rounds=2,
        )

        self.assertEqual(brief["route"], "revise")
        self.assertEqual(brief["fix_round"], 0)
        self.assertEqual(brief["max_fix_rounds"], 2)
        self.assertEqual(brief["next_fix_round"], 1)
        self.assertEqual(brief["remaining_fix_rounds"], 2)
        self.assertEqual(len(brief["blocking_findings"]), 1)
        self.assertEqual(brief["blocking_findings"][0]["id"], "F1")
        self.assertIn("fix round 1 of 2", brief["next_action"].lower())

        # Second round still within budget (fix_round=1 < max_fix_rounds=2).
        brief_round_2 = decision_brief.route_decision(
            review,
            gate_status="passed",
            fix_round=1,
            max_fix_rounds=2,
        )
        self.assertEqual(brief_round_2["route"], "revise")
        self.assertEqual(brief_round_2["next_fix_round"], 2)
        self.assertEqual(brief_round_2["remaining_fix_rounds"], 1)

    def test_revise_on_failed_gate_within_fix_budget(self) -> None:
        review = _sample_review(verdict="pass")
        brief = decision_brief.route_decision(
            review,
            gate_status="failed",
            gate_details={
                "status": "failed",
                "checks_run": ["unittest", "lint"],
                "failed_checks": ["unittest"],
            },
            fix_round=0,
            max_fix_rounds=2,
        )

        self.assertEqual(brief["route"], "revise")
        self.assertEqual(brief["next_fix_round"], 1)
        self.assertEqual(brief["remaining_fix_rounds"], 2)
        self.assertEqual(brief["checks"]["failed_checks"], ["unittest"])
        self.assertTrue(any("unittest" in r for r in brief["reasons"]))

    def test_escalate_on_missing_or_malformed_review_record(self) -> None:
        for bad_record in (None, [], "not-a-dict", 42):
            with self.subTest(bad_record=bad_record):
                brief = decision_brief.route_decision(bad_record)  # type: ignore[arg-type]
                self.assertEqual(brief["route"], "escalate")
                self.assertTrue(any("review record" in r.lower() for r in brief["reasons"]))

    def test_escalate_on_review_gate_errors(self) -> None:
        review = _sample_review(verdict="pass")
        brief = decision_brief.route_decision(
            review,
            review_gate_errors=["stale or missing head_sha", "sensitive files not reviewed: pyproject.toml"],
            gate_status="passed",
        )
        self.assertEqual(brief["route"], "escalate")
        self.assertEqual(len(brief["review_gate_errors"]), 2)
        self.assertTrue(any("stale or missing head_sha" in r for r in brief["reasons"]))

    def test_escalate_on_skipped_not_run_or_unknown_gate_status(self) -> None:
        review = _sample_review(verdict="pass")
        for status in ("skipped", "not_run", "unknown", "", 123):
            with self.subTest(status=status):
                brief = decision_brief.route_decision(review, gate_status=status)  # type: ignore[arg-type]
                self.assertEqual(brief["route"], "escalate")

    def test_escalate_on_skipped_required_checks(self) -> None:
        review = _sample_review(verdict="pass")
        brief = decision_brief.route_decision(
            review,
            gate_status="passed",
            gate_details={
                "checks_run": ["unit-tests"],
                "skipped_checks": ["integration-tests"],
            },
        )
        self.assertEqual(brief["route"], "escalate")
        self.assertTrue(any("integration-tests" in r for r in brief["reasons"]))

    def test_escalate_on_native_check_failure_skipped_or_stale_revision(self) -> None:
        review = _sample_review(verdict="pass")

        cases = [
            ("failed_bool", _sample_native_check(passed=False, problem="Xcode test target failed")),
            ("failed_tests", _sample_native_check(passed=True, failed_tests=1)),
            ("skipped_status", {"kind": "macOS host", "status": "skipped", "reason": "no simulator"}),
            ("stale_revision", _sample_native_check(passed=True, revision=OTHER_SHA)),
            ("missing_indicator", {"kind": "macOS host", "scheme": "App"}),
            ("malformed_type", "passed"),
        ]
        for label, native_payload in cases:
            with self.subTest(case=label):
                brief = decision_brief.route_decision(
                    review,
                    gate_status="passed",
                    gate_details={"native_check": native_payload},
                )
                self.assertEqual(brief["route"], "escalate")

    def test_escalate_on_gate_details_inconsistency(self) -> None:
        review = _sample_review(verdict="pass")
        brief_mismatch = decision_brief.route_decision(
            review,
            gate_status="passed",
            gate_details={"status": "failed"},
        )
        self.assertEqual(brief_mismatch["route"], "escalate")

        brief_failed_list = decision_brief.route_decision(
            review,
            gate_status="passed",
            gate_details={"failed_checks": ["lint"]},
        )
        self.assertEqual(brief_failed_list["route"], "escalate")

    def test_escalate_on_worker_protected_control_touched_bool_and_list(self) -> None:
        review = _sample_review(verdict="pass")

        # sandbox_worker.py schema: bool + protected_control_paths list
        brief_bool = decision_brief.route_decision(
            review,
            worker_receipt=_sample_worker_receipt(
                ok=True,
                protected_control_touched=True,
                protected_control_paths=[".agents/workflow.json"],
            ),
        )
        self.assertEqual(brief_bool["route"], "escalate")
        self.assertTrue(any(".agents/workflow.json" in r for r in brief_bool["reasons"]))

        # List schema directly in protected_control_touched
        brief_list = decision_brief.route_decision(
            review,
            worker_receipt=_sample_worker_receipt(
                ok=True,
                protected_control_touched=[".github/workflows/ci.yml"],
            ),
        )
        self.assertEqual(brief_list["route"], "escalate")
        self.assertTrue(any(".github/workflows/ci.yml" in r for r in brief_list["reasons"]))

    def test_escalate_on_worker_failures_and_unreviewed_sensitive_paths(self) -> None:
        review = _sample_review(verdict="pass", sensitive_files_reviewed=[])

        cases = [
            ("worker_not_ok", _sample_worker_receipt(ok=False, error="exit code 1")),
            ("worker_timed_out", _sample_worker_receipt(ok=True, timed_out=True)),
            ("unapproved_sensitive", _sample_worker_receipt(ok=True, unapproved_sensitive_paths=["pyproject.toml"])),
            ("policy_violations", _sample_worker_receipt(ok=True, policy_violations=["control edit"])),
            ("unreviewed_sensitive", _sample_worker_receipt(ok=True, sensitive_paths=["pyproject.toml"])),
        ]
        for label, receipt in cases:
            with self.subTest(case=label):
                brief = decision_brief.route_decision(review, worker_receipt=receipt)
                self.assertEqual(brief["route"], "escalate")

    def test_escalate_on_scope_permission_and_ambiguity(self) -> None:
        review = _sample_review(verdict="changes_requested")

        # Escalation must always win even when fix rounds remain!
        brief_scope = decision_brief.route_decision(
            review, fix_round=0, max_fix_rounds=2, scope_expansion_requested=True
        )
        self.assertEqual(brief_scope["route"], "escalate")
        self.assertTrue(any("scope expansion" in r.lower() for r in brief_scope["reasons"]))

        brief_perm = decision_brief.route_decision(
            review, fix_round=0, max_fix_rounds=2, permission_change_requested=True
        )
        self.assertEqual(brief_perm["route"], "escalate")
        self.assertTrue(any("permission" in r.lower() for r in brief_perm["reasons"]))

        brief_ambig = decision_brief.route_decision(
            review,
            fix_round=0,
            max_fix_rounds=2,
            ambiguity_notes=["Unclear whether CLI should overwrite existing lockfiles."],
        )
        self.assertEqual(brief_ambig["route"], "escalate")
        self.assertTrue(any("ambiguity" in r.lower() for r in brief_ambig["reasons"]))

    def test_escalate_on_unknown_or_blocking_verdict(self) -> None:
        for bad_verdict in ("fail", "blocked", "error", "", None, 99):
            with self.subTest(verdict=bad_verdict):
                review = _sample_review()
                if bad_verdict is None:
                    review.pop("verdict")
                else:
                    review["verdict"] = bad_verdict
                brief = decision_brief.route_decision(review)
                self.assertEqual(brief["route"], "escalate")

    def test_escalate_on_exhausted_max_fix_rounds(self) -> None:
        review_changes = _sample_review(
            verdict="changes_requested",
            findings=[
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "src/a.py",
                    "line": 5,
                    "blocking": True,
                    "status": "open",
                    "problem": "Null dereference",
                }
            ],
        )
        brief_review_exhausted = decision_brief.route_decision(
            review_changes, gate_status="passed", fix_round=2, max_fix_rounds=2
        )
        self.assertEqual(brief_review_exhausted["route"], "escalate")
        self.assertEqual(brief_review_exhausted["remaining_fix_rounds"], 0)
        self.assertIsNone(brief_review_exhausted["next_fix_round"])
        self.assertTrue(any("exhausted" in r.lower() for r in brief_review_exhausted["reasons"]))

        review_pass = _sample_review(verdict="pass")
        brief_gate_exhausted = decision_brief.route_decision(
            review_pass, gate_status="failed", fix_round=2, max_fix_rounds=2
        )
        self.assertEqual(brief_gate_exhausted["route"], "escalate")
        self.assertTrue(any("exhausted" in r.lower() for r in brief_gate_exhausted["reasons"]))

    def test_escalate_on_inconsistent_pass_with_open_blocking_findings(self) -> None:
        review = _sample_review(
            verdict="pass",
            findings=[
                {
                    "id": "F9",
                    "severity": "critical",
                    "path": "src/auth.py",
                    "line": 88,
                    "blocking": True,
                    "status": "open",
                    "problem": "Missing signature check.",
                }
            ],
        )
        brief = decision_brief.route_decision(review, gate_status="passed")
        self.assertEqual(brief["route"], "escalate")
        self.assertTrue(any("inconsistent" in r.lower() for r in brief["reasons"]))

    def test_escalate_on_incomplete_coverage_or_malformed_findings_or_bad_rounds(self) -> None:
        review_cov = _sample_review(
            verdict="pass",
            coverage={"complete_diff": False, "acceptance_criteria": True, "test_evidence": True},
        )
        self.assertEqual(decision_brief.route_decision(review_cov)["route"], "escalate")

        review_bad_findings = _sample_review(verdict="pass")
        review_bad_findings["findings"] = [{"id": "F1", "blocking": "yes"}]
        self.assertEqual(decision_brief.route_decision(review_bad_findings)["route"], "escalate")

        review_ok = _sample_review(verdict="pass")
        self.assertEqual(
            decision_brief.route_decision(review_ok, fix_round=-1)["route"], "escalate"
        )
        self.assertEqual(
            decision_brief.route_decision(review_ok, max_fix_rounds=True)["route"], "escalate"  # type: ignore[arg-type]
        )


class MarkdownRenderingTests(unittest.TestCase):
    def test_render_markdown_for_all_three_routes(self) -> None:
        ready_brief = decision_brief.route_decision(
            _sample_review(verdict="pass", sensitive_files_reviewed=["pyproject.toml"]),
            gate_details={
                "checks_run": ["unittest"],
                "native_check": _sample_native_check(passed=True),
            },
            residual_risks=["Host check executed on macOS runner only."],
        )
        ready_md = decision_brief.render_markdown(ready_brief)
        self.assertIn("# Decision Brief: READY FOR HUMAN MERGE", ready_md)
        self.assertIn("Advisory only", ready_md)
        self.assertIn(HEAD_SHA, ready_md)
        self.assertIn(BASE_SHA, ready_md)
        self.assertIn("gpt-6.1-sol", ready_md)
        self.assertIn("`pyproject.toml`", ready_md)
        self.assertIn("Host check executed on macOS runner only.", ready_md)
        self.assertIn("Non-Portable / Host Checks", ready_md)
        self.assertTrue(ready_md.endswith("\n"))

        revise_brief = decision_brief.route_decision(
            _sample_review(
                verdict="changes_requested",
                findings=[
                    {
                        "id": "F1",
                        "severity": "high",
                        "path": "src/foo.py",
                        "line": 12,
                        "blocking": True,
                        "status": "open",
                        "problem": "Missing bounds check.",
                    }
                ],
            ),
            gate_status="failed",
            gate_details={"status": "failed", "failed_checks": ["pytest"]},
            fix_round=0,
            max_fix_rounds=2,
        )
        revise_md = decision_brief.render_markdown(revise_brief)
        self.assertIn("# Decision Brief: REVISE", revise_md)
        self.assertIn("## Actionable Blockers", revise_md)
        self.assertIn("[F1]", revise_md)
        self.assertIn("src/foo.py:12", revise_md)
        self.assertIn("`pytest`", revise_md)

        escalate_brief = decision_brief.route_decision(
            _sample_review(verdict="pass"),
            review_gate_errors=["stale or missing head_sha"],
            scope_expansion_requested=True,
            permission_change_requested=True,
            ambiguity_notes=["Choose retry backoff curve."],
            worker_receipt=_sample_worker_receipt(
                ok=True,
                protected_control_touched=True,
                protected_control_paths=[".agents/workflow.json"],
            ),
        )
        escalate_md = decision_brief.render_markdown(escalate_brief)
        self.assertIn("# Decision Brief: ESCALATE TO HUMAN", escalate_md)
        self.assertIn("## Human Decision Points", escalate_md)
        self.assertIn("Scope expansion requested", escalate_md)
        self.assertIn("Permission/boundary change requested", escalate_md)
        self.assertIn("Choose retry backoff curve.", escalate_md)
        self.assertIn("stale or missing head_sha", escalate_md)
        self.assertIn(".agents/workflow.json", escalate_md)


class AdvisoryHistoryTests(unittest.TestCase):
    def test_append_outcome_and_summarize_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "nested" / "advisory-history.jsonl"

            empty = decision_brief.summarize_history(history)
            self.assertEqual(empty["total"], 0)
            self.assertEqual(empty["agreement_rate"], 0.0)
            self.assertEqual(empty["interventions"], 0)
            self.assertEqual(empty["escalations"], 0)
            self.assertEqual(empty["missed_escalations"], 0)

            e1 = decision_brief.append_outcome(
                history,
                head_sha=HEAD_SHA,
                advised_route="ready_for_human_merge",
                human_decision="merge",
                notes="Clean merge",
            )
            self.assertTrue(e1["agreed"])

            e2 = decision_brief.append_outcome(
                history,
                head_sha=HEAD_SHA,
                advised_route="revise",
                human_decision="revise",
            )
            self.assertTrue(e2["agreed"])

            e3 = decision_brief.append_outcome(
                history,
                head_sha=HEAD_SHA,
                advised_route="escalate",
                human_decision="escalate",
                notes="Needed product call",
            )
            self.assertTrue(e3["agreed"])

            # Missed escalation #1: advisory said ready_for_human_merge, human escalated
            e4 = decision_brief.append_outcome(
                history,
                head_sha=OTHER_SHA,
                advised_route="ready_for_human_merge",
                human_decision="escalate",
                notes="Subtle regression caught by maintainer",
            )
            self.assertFalse(e4["agreed"])

            # Missed escalation #2: advisory said revise, human rejected
            e5 = decision_brief.append_outcome(
                history,
                head_sha=OTHER_SHA,
                advised_route="revise",
                human_decision="reject",
                notes="Wrong approach entirely",
            )
            self.assertFalse(e5["agreed"])

            # Override without missed escalation: advisory escalated, human merged
            e6 = decision_brief.append_outcome(
                history,
                head_sha=OTHER_SHA,
                advised_route="escalate",
                human_decision="merge",
                notes="Accepted residual risk manually",
            )
            self.assertFalse(e6["agreed"])

            summary = decision_brief.summarize_history(history)
            self.assertEqual(summary["total"], 6)
            self.assertEqual(summary["agreed"], 3)
            self.assertEqual(summary["agreement_rate"], 0.5)
            self.assertEqual(summary["interventions"], 3)
            self.assertEqual(summary["escalations"], 2)
            self.assertEqual(summary["missed_escalations"], 2)
            self.assertEqual(summary["by_advised_route"]["ready_for_human_merge"], 2)
            self.assertEqual(summary["by_advised_route"]["revise"], 2)
            self.assertEqual(summary["by_advised_route"]["escalate"], 2)

    def test_history_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "history.jsonl"
            with self.assertRaises(ValueError):
                decision_brief.append_outcome(
                    history,
                    head_sha=HEAD_SHA,
                    advised_route="auto_merge",
                    human_decision="merge",
                )
            with self.assertRaises(ValueError):
                decision_brief.append_outcome(
                    history,
                    head_sha=HEAD_SHA,
                    advised_route="revise",
                    human_decision="ship_it",
                )

            history.write_text("{not valid json\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                decision_brief.summarize_history(history)


class DecisionBriefCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)

    def _write_json(self, name: str, payload: Any) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        return path

    def test_cli_outputs_json_md_and_files(self) -> None:
        review_path = self._write_json("review.json", _sample_review(verdict="pass"))
        gate_path = self._write_json(
            "gate.json",
            {
                "status": "passed",
                "checks_run": ["python3 -m unittest discover -s tests -q"],
                "native_check": _sample_native_check(passed=True),
            },
        )
        worker_path = self._write_json("worker.json", _sample_worker_receipt(ok=True))
        out_json = self.tmp / "out" / "brief.json"
        out_md = self.tmp / "out" / "brief.md"
        history_path = self.tmp / "out" / "history.jsonl"

        code, stdout, stderr = _run_cli(
            [
                "--review",
                str(review_path),
                "--gate-json",
                str(gate_path),
                "--worker-receipt",
                str(worker_path),
                "--residual-risk",
                "Requires manual smoke test in staging.",
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--history",
                str(history_path),
                "--human-decision",
                "merge",
                "--human-notes",
                "Verified and merged",
                "--fail-unless-ready",
            ]
        )

        self.assertEqual(code, 0, msg=stderr)
        self.assertIn("# Decision Brief: READY FOR HUMAN MERGE", stdout)
        self.assertTrue(out_json.is_file())
        self.assertTrue(out_md.is_file())
        saved_json = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(saved_json["route"], "ready_for_human_merge")
        self.assertEqual(out_md.read_text(encoding="utf-8"), stdout)

        # Standalone history summary via CLI
        sum_code, sum_out, sum_err = _run_cli(
            ["--history", str(history_path), "--summarize-history", "--json"]
        )
        self.assertEqual(sum_code, 0, msg=sum_err)
        summary = json.loads(sum_out)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["agreement_rate"], 1.0)
        self.assertEqual(summary["missed_escalations"], 0)

    def test_cli_json_mode_and_fail_unless_ready_exit_codes(self) -> None:
        revise_review = self._write_json(
            "revise.json",
            _sample_review(
                verdict="changes_requested",
                findings=[
                    {
                        "id": "F1",
                        "severity": "high",
                        "path": "src/x.py",
                        "line": 3,
                        "blocking": True,
                        "status": "open",
                        "problem": "Unhandled None input",
                    }
                ],
            ),
        )

        # Default exit code is 0 on valid brief generation even for revise
        code_ok, out_ok, err_ok = _run_cli(["--review", str(revise_review), "--json"])
        self.assertEqual(code_ok, 0, msg=err_ok)
        payload = json.loads(out_ok)
        self.assertEqual(payload["route"], "revise")
        self.assertEqual(payload["next_fix_round"], 1)

        # --fail-unless-ready exits 1 on revise
        code_fail_revise, _, _ = _run_cli(
            ["--review", str(revise_review), "--fail-unless-ready"]
        )
        self.assertEqual(code_fail_revise, 1)

        # --fail-unless-ready exits 1 on escalate (e.g. --gate-error or --scope-expansion)
        pass_review = self._write_json("pass.json", _sample_review(verdict="pass"))
        code_fail_esc, out_esc, _ = _run_cli(
            [
                "--review",
                str(pass_review),
                "--gate-error",
                "stale or missing head_sha",
                "--scope-expansion",
                "--permission-change",
                "--ambiguity",
                "Clarify error code",
                "--fail-unless-ready",
                "--json",
            ]
        )
        self.assertEqual(code_fail_esc, 1)
        esc_payload = json.loads(out_esc)
        self.assertEqual(esc_payload["route"], "escalate")

    def test_cli_invalid_arguments_and_unreadable_files_exit_one(self) -> None:
        missing_path = self.tmp / "does-not-exist.json"
        bad_json_path = self.tmp / "bad.json"
        bad_json_path.write_text("{broken json", encoding="utf-8")
        non_obj_json_path = self._write_json("list.json", ["not", "an", "object"])
        valid_review = self._write_json("valid.json", _sample_review(verdict="pass"))

        failing_invocations = [
            [],
            ["--unknown-flag"],
            ["--review", str(missing_path)],
            ["--review", str(bad_json_path)],
            ["--review", str(non_obj_json_path)],
            ["--review", str(valid_review), "--gate-json", str(missing_path)],
            ["--review", str(valid_review), "--worker-receipt", str(missing_path)],
            ["--review", str(valid_review), "--fix-round", "-1"],
            ["--review", str(valid_review), "--max-fix-rounds", "-2"],
            ["--review", str(valid_review), "--human-decision", "merge"],
            ["--summarize-history"],
        ]
        for argv in failing_invocations:
            with self.subTest(argv=argv):
                code, _, _ = _run_cli(argv)
                self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
