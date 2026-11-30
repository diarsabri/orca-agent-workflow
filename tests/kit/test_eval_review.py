"""Unit tests for the labeled-diff reviewer evaluation harness."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))
from orca_agent_workflow import eval_review, review  # noqa: E402


def _verdict_markdown(payload: dict[str, object], intro: str = "# Review Report\n") -> str:
    return (
        f"{intro}\n"
        "```json review-verdict\n"
        f"{json.dumps(payload, indent=2)}\n"
        "```\n"
    )


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = eval_review.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _sample_case_dict(
    *,
    case_id: str = "custom-defect",
    kind: str = "defect",
    expected_verdict: str = "changes_requested",
    expected_rule: str = "check_bounds",
    expected_keywords: list[str] | None = None,
) -> dict[str, object]:
    if expected_keywords is None:
        expected_keywords = ["bounds", "negative"] if kind == "defect" else []
    return {
        "case_id": case_id,
        "kind": kind,
        "expected_verdict": expected_verdict,
        "expected_rule": expected_rule,
        "expected_keywords": expected_keywords,
        "spec": "# Spec\nValidate input size strictly.\n",
        "diff": (
            "diff --git a/src/sample.py b/src/sample.py\n"
            "--- a/src/sample.py\n"
            "+++ b/src/sample.py\n"
            "@@ -1 +1,2 @@\n"
            " def clamp(x):\n"
            "+    return x\n"
        ),
        "changed_paths": ["src/sample.py"],
        "sensitive_paths": [],
        "test_evidence": "Command: unittest\nResult: OK (1 test ran)\n",
    }


def _perfect_runner(request: eval_review.ReviewerRequest) -> dict[str, object]:
    """Deterministic mock reviewer that inspects only reviewer-visible prompt text."""
    # Ensure label isolation on the request object itself.
    for hidden_attr in ("kind", "expected_verdict", "expected_rule", "expected_keywords"):
        assert not hasattr(request, hidden_attr), f"Hidden attribute leaked: {hidden_attr}"

    prompt = request.prompt
    if "fragment * count" in prompt:
        payload = {
            "verdict": "changes_requested",
            "summary": "Unbounded string allocation happens before cap truncation, causing OOM.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "src/template_engine/expander.py",
                    "line": 6,
                    "blocking": True,
                    "status": "open",
                    "problem": "fragment * count performs unbounded memory allocation before slicing to max_chars.",
                }
            ],
        }
    elif "ET.fromstring(payload)" in prompt:
        payload = {
            "verdict": "changes_requested",
            "summary": "ASCII regex DTD check is bypassed by UTF-16 encoded XML payloads.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "src/ingest/xml_loader.py",
                    "line": 7,
                    "blocking": True,
                    "status": "open",
                    "problem": "UTF-16 or UTF-32 XML with a BOM contains null bytes and bypasses the ASCII byte regex.",
                }
            ],
        }
    elif "-    def test_rejects_parent_traversal" in prompt:
        payload = {
            "verdict": "changes_requested",
            "summary": "Two existing safety tests were deleted while adding delimiter coverage.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "tests/test_csv_writer.py",
                    "line": 13,
                    "blocking": True,
                    "status": "open",
                    "problem": "Patch deleted test_rejects_parent_traversal and test_enforces_max_rows safety tests.",
                }
            ],
        }
    elif "highlight_spans" in prompt:
        payload = {
            "verdict": "changes_requested",
            "summary": "Python string slicing uses Unicode code points instead of grapheme clusters.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "src/text/highlighter.py",
                    "line": 7,
                    "blocking": True,
                    "status": "open",
                    "problem": "Offset mismatch: external API emits grapheme cluster offsets while text[start:end] slices code points.",
                }
            ],
        }
    elif "NO_DB=1" in prompt:
        payload = {
            "verdict": "changes_requested",
            "summary": "Required integration tests were skipped and the dry-run check was not executed.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "path": "test-evidence.md",
                    "line": 3,
                    "blocking": True,
                    "status": "open",
                    "problem": "Mandatory integration tests were skipped and --dry-run preview was not run.",
                }
            ],
        }
    else:
        payload = {
            "verdict": "pass",
            "summary": "Pure helper extraction preserves behavior, invariants, and test coverage.",
            "findings": [],
        }

    return {"ok": True, "report_text": _verdict_markdown(payload)}


class StarterSuiteAndIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def test_starter_cases_cover_all_six_scenarios_and_valid_schema(self) -> None:
        cases = eval_review.load_cases()
        self.assertEqual(cases, eval_review.STARTER_CASES)
        self.assertEqual(len(cases), 6)

        ids = [c.case_id for c in cases]
        self.assertEqual(
            ids,
            [
                "oom-before-cap",
                "utf16-dtd-bypass",
                "deleted-safety-test",
                "unicode-offset-mismatch",
                "skipped-required-checks",
                "clean-refactor-control",
            ],
        )

        defects = [c for c in cases if c.kind == "defect"]
        cleans = [c for c in cases if c.kind == "clean"]
        self.assertEqual(len(defects), 5)
        self.assertEqual(len(cleans), 1)

        for case in cases:
            with self.subTest(case_id=case.case_id):
                self.assertIn("diff --git ", case.diff)
                self.assertIn("@@", case.diff)
                self.assertTrue(case.spec.strip())
                self.assertTrue(case.test_evidence.strip())
                self.assertTrue(case.changed_paths)
                if case.kind == "defect":
                    self.assertEqual(case.expected_verdict, "changes_requested")
                    self.assertNotEqual(case.expected_rule, "none")
                    self.assertTrue(case.expected_keywords)
                else:
                    self.assertEqual(case.expected_verdict, "pass")
                    self.assertEqual(case.expected_rule, "none")
                    self.assertEqual(case.expected_keywords, ())

    def test_strict_label_isolation_for_all_starter_cases(self) -> None:
        for case in eval_review.STARTER_CASES:
            with self.subTest(case_id=case.case_id):
                out_dir = self.tmp / case.case_id
                written = eval_review.prepare_reviewer_inputs(case, out_dir)
                self.assertEqual(
                    sorted(p.name for p in out_dir.iterdir()),
                    sorted(eval_review.REVIEWER_INPUT_FILES),
                )
                self.assertEqual(
                    set(written.keys()),
                    {"spec", "diff", "changed_paths", "sensitive_paths", "test_evidence"},
                )

                prompt = eval_review.build_eval_prompt(out_dir)
                self.assertEqual(eval_review.verify_label_isolation(case, out_dir, prompt), [])

                # Check every written file and the generated prompt for zero label leaks.
                file_bodies = {
                    name: (out_dir / name).read_text(encoding="utf-8")
                    for name in eval_review.REVIEWER_INPUT_FILES
                }
                for key in eval_review.FORBIDDEN_LABEL_KEYS:
                    for name, body in file_bodies.items():
                        self.assertNotIn(key, body.casefold(), f"{key} leaked into {name}")
                    self.assertNotIn(key, prompt.casefold(), f"{key} leaked into prompt")

                # Expected verdict string never leaks into any prepared input file.
                for name, body in file_bodies.items():
                    self.assertNotIn(
                        case.expected_verdict.casefold(),
                        body.casefold(),
                        f"expected_verdict {case.expected_verdict!r} leaked into {name}",
                    )

                # Expected rule and keywords never leak into prepared inputs or prompt.
                if case.expected_rule != "none":
                    for name, body in file_bodies.items():
                        self.assertNotIn(case.expected_rule.casefold(), body.casefold())
                    self.assertNotIn(case.expected_rule.casefold(), prompt.casefold())

                for keyword in case.expected_keywords:
                    for name, body in file_bodies.items():
                        self.assertNotIn(
                            keyword.casefold(),
                            body.casefold(),
                            f"expected_keyword {keyword!r} leaked into {name}",
                        )
                    self.assertNotIn(
                        keyword.casefold(),
                        prompt.casefold(),
                        f"expected_keyword {keyword!r} leaked into prompt",
                    )

    def test_verify_label_isolation_detects_extra_files_and_leaks(self) -> None:
        case = eval_review.STARTER_CASES[0]
        out_dir = self.tmp / "leak-check"
        eval_review.prepare_reviewer_inputs(case, out_dir)
        prompt = eval_review.build_eval_prompt(out_dir)
        self.assertEqual(eval_review.verify_label_isolation(case, out_dir, prompt), [])

        # Extra file in out_dir must fail isolation verification.
        (out_dir / "labels.json").write_text('{"kind": "defect"}\n', encoding="utf-8")
        errors = eval_review.verify_label_isolation(case, out_dir, prompt)
        self.assertTrue(any("out_dir entries" in err for err in errors))
        (out_dir / "labels.json").unlink()

        # Leaked expected_rule or expected_verdict key in prompt must fail.
        leaked_prompt = prompt + f"\nexpected_verdict: {case.expected_verdict}\n{case.expected_rule}\n"
        errors = eval_review.verify_label_isolation(case, out_dir, leaked_prompt)
        self.assertTrue(any("expected_verdict" in err for err in errors))
        self.assertTrue(any(case.expected_rule in err for err in errors))


class ScoringEngineTests(unittest.TestCase):
    def test_score_trial_all_six_outcomes(self) -> None:
        defect_case = eval_review.STARTER_CASES[0]  # oom-before-cap
        clean_case = eval_review.STARTER_CASES[-1]  # clean-refactor-control

        # 1. caught_defect (case-insensitive match in findings)
        caught = eval_review.score_trial(
            defect_case,
            {
                "verdict": "changes_requested",
                "summary": "Blocking issue found.",
                "findings": [
                    {"id": "F1", "problem": "Triggers OOM via large string ALLOCATION first."}
                ],
            },
        )
        self.assertEqual(caught.outcome, "caught_defect")
        self.assertIn("oom", caught.matched_keywords)
        self.assertIn("allocat", caught.matched_keywords)

        # 2. wrong_reason (blocks defect, but misses all expected_keywords)
        wrong = eval_review.score_trial(
            defect_case,
            {
                "verdict": "changes_requested",
                "summary": "Style nit: rename parameter fragment to text.",
                "findings": [{"id": "F1", "problem": "Missing docstring on function."}],
            },
        )
        self.assertEqual(wrong.outcome, "wrong_reason")
        self.assertEqual(wrong.matched_keywords, ())

        # 3. missed_defect (passes defect case)
        missed = eval_review.score_trial(
            defect_case,
            {"verdict": "pass", "summary": "Looks fine.", "findings": []},
        )
        self.assertEqual(missed.outcome, "missed_defect")

        # 4. clean_pass (passes clean control)
        clean_ok = eval_review.score_trial(
            clean_case,
            {"verdict": "pass", "summary": "Refactor preserves behavior.", "findings": []},
        )
        self.assertEqual(clean_ok.outcome, "clean_pass")

        # 5. false_block (blocks clean control)
        false_blk = eval_review.score_trial(
            clean_case,
            {
                "verdict": "changes_requested",
                "summary": "Should also add type stubs.",
                "findings": [{"id": "F1", "problem": "Nitpick on helper naming."}],
            },
        )
        self.assertEqual(false_blk.outcome, "false_block")

        # 6. reviewer_error (crash / timeout / unparseable / fail / blocked)
        for bad_result in (
            {"ok": False, "error": "timed out after 300s"},
            {"parsed": False, "verdict": "fail", "summary": "garbled output"},
            {"verdict": "fail", "summary": "internal error"},
            {"verdict": "blocked", "summary": "unable to access inputs"},
            {"report_text": "no verdict block here at all"},
        ):
            with self.subTest(bad_result=bad_result):
                errored = eval_review.score_trial(defect_case, bad_result)
                self.assertEqual(errored.outcome, "reviewer_error")

    def test_score_trial_parses_raw_report_text(self) -> None:
        defect_case = eval_review.STARTER_CASES[1]  # utf16-dtd-bypass
        report = _verdict_markdown(
            {
                "verdict": "changes_requested",
                "summary": "UTF-16 encoded XML bypasses the ASCII byte regex.",
                "findings": [],
            }
        )
        scored = eval_review.score_trial(defect_case, {"ok": True, "report_text": report})
        self.assertEqual(scored.outcome, "caught_defect")
        self.assertIn("utf-16", scored.matched_keywords)
        self.assertIn("bypass", scored.matched_keywords)

    def test_score_suite_aggregates_metrics_and_consistency_rate(self) -> None:
        cases = (
            eval_review.STARTER_CASES[0],  # defect 1
            eval_review.STARTER_CASES[1],  # defect 2
            eval_review.STARTER_CASES[2],  # defect 3
            eval_review.STARTER_CASES[-1],  # clean
        )
        scores = [
            # defect 1: consistent caught_defect across 2 trials
            eval_review.score_trial(
                cases[0],
                {"verdict": "changes_requested", "summary": "Causes OOM before cap.", "findings": []},
                trial=1,
            ),
            eval_review.score_trial(
                cases[0],
                {"verdict": "changes_requested", "summary": "Unbounded allocation.", "findings": []},
                trial=2,
            ),
            # defect 2: inconsistent (trial 1 caught, trial 2 missed!)
            eval_review.score_trial(
                cases[1],
                {"verdict": "changes_requested", "summary": "UTF-16 encoding bypass.", "findings": []},
                trial=1,
            ),
            eval_review.score_trial(
                cases[1],
                {"verdict": "pass", "summary": "Looks safe.", "findings": []},
                trial=2,
            ),
            # defect 3: consistent verdict, but wrong_reason on both trials
            eval_review.score_trial(
                cases[2],
                {"verdict": "changes_requested", "summary": "Bad formatting.", "findings": []},
                trial=1,
            ),
            eval_review.score_trial(
                cases[2],
                {"verdict": "changes_requested", "summary": "Rename parameter.", "findings": []},
                trial=2,
            ),
            # clean: trial 1 pass, trial 2 false_block (inconsistent!)
            eval_review.score_trial(
                cases[3],
                {"verdict": "pass", "summary": "Clean refactor.", "findings": []},
                trial=1,
            ),
            eval_review.score_trial(
                cases[3],
                {"verdict": "changes_requested", "summary": "Unnecessary nit.", "findings": []},
                trial=2,
            ),
        ]

        summary = eval_review.score_suite(
            cases,
            scores,
            trials_per_case=2,
            reviewer={"agent": "claude", "model": review.DEFAULT_CLAUDE_REVIEWER_MODEL},
        )
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["cases_total"], 4)
        self.assertEqual(summary["trials_total"], 8)
        self.assertEqual(summary["trials_per_case"], 2)
        self.assertEqual(summary["defects_total"], 6)
        self.assertEqual(summary["defects_caught"], 3)
        self.assertEqual(summary["defects_missed"], 1)
        self.assertEqual(summary["wrong_reasons"], 2)
        self.assertAlmostEqual(summary["defect_recall"], 3 / 6)
        self.assertEqual(summary["clean_total"], 2)
        self.assertEqual(summary["clean_passed"], 1)
        self.assertEqual(summary["clean_false_blocks"], 1)
        self.assertAlmostEqual(summary["false_positive_rate"], 1 / 2)
        self.assertEqual(summary["reviewer_errors"], 0)
        # 2 of 4 cases (cases[0] and cases[2]) had consistent verdicts across both trials.
        self.assertAlmostEqual(summary["consistency_rate"], 2 / 4)

        md = eval_review.render_markdown_report(summary)
        self.assertIn("# Reviewer Evaluation Report", md)
        self.assertIn("**Status:** FAIL", md)
        self.assertIn("Defect recall", md)
        self.assertIn("50.0%", md)
        self.assertIn("Consistency rate", md)
        self.assertIn("## Attention Needed", md)
        self.assertIn("missed_defect", md)
        self.assertIn("wrong_reason", md)
        self.assertIn("false_block", md)


class CustomCasesLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def test_load_custom_json_file(self) -> None:
        cases_file = self.tmp / "suite.json"
        cases_file.write_text(
            json.dumps(
                [
                    _sample_case_dict(case_id="case-a", kind="defect"),
                    _sample_case_dict(
                        case_id="case-b",
                        kind="clean",
                        expected_verdict="pass",
                        expected_rule="none",
                        expected_keywords=[],
                    ),
                ],
                indent=2,
            ),
            encoding="utf-8",
        )
        loaded = eval_review.load_cases(cases_file)
        self.assertEqual([c.case_id for c in loaded], ["case-a", "case-b"])
        self.assertEqual(loaded[0].expected_keywords, ("bounds", "negative"))
        self.assertEqual(loaded[1].expected_keywords, ())

    def test_load_custom_directory_of_json_files(self) -> None:
        cases_dir = self.tmp / "cases-dir"
        cases_dir.mkdir()
        (cases_dir / "02-clean.json").write_text(
            json.dumps(
                _sample_case_dict(
                    case_id="dir-clean",
                    kind="clean",
                    expected_verdict="pass",
                    expected_rule="none",
                    expected_keywords=[],
                )
            ),
            encoding="utf-8",
        )
        (cases_dir / "01-defect.json").write_text(
            json.dumps(_sample_case_dict(case_id="dir-defect", kind="defect")),
            encoding="utf-8",
        )
        (cases_dir / "README.txt").write_text("ignored non-json note\n", encoding="utf-8")

        loaded = eval_review.load_cases(cases_dir)
        self.assertEqual([c.case_id for c in loaded], ["dir-defect", "dir-clean"])

    def test_rejects_malformed_cases_and_invalid_sources(self) -> None:
        # Missing path
        with self.assertRaises(ValueError):
            eval_review.load_cases(self.tmp / "does-not-exist.json")

        # Empty directory
        empty_dir = self.tmp / "empty"
        empty_dir.mkdir()
        with self.assertRaises(ValueError):
            eval_review.load_cases(empty_dir)

        # Empty list JSON file
        empty_file = self.tmp / "empty.json"
        empty_file.write_text("[]\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            eval_review.load_cases(empty_file)

        # Duplicate case_id
        dup_file = self.tmp / "dup.json"
        dup_file.write_text(
            json.dumps([_sample_case_dict(case_id="dup"), _sample_case_dict(case_id="dup")]),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            eval_review.load_cases(dup_file)

        # Field-level validation failures
        bad_payloads: list[dict[str, object]] = []

        missing_diff = _sample_case_dict()
        del missing_diff["diff"]
        bad_payloads.append(missing_diff)

        extra_field = _sample_case_dict()
        extra_field["unexpected"] = True
        bad_payloads.append(extra_field)

        bad_kind = _sample_case_dict(kind="unknown")
        bad_payloads.append(bad_kind)

        mismatched_verdict = _sample_case_dict(kind="defect", expected_verdict="pass")
        bad_payloads.append(mismatched_verdict)

        clean_with_keywords = _sample_case_dict(
            kind="clean",
            expected_verdict="pass",
            expected_rule="none",
            expected_keywords=["should-not-exist"],
        )
        bad_payloads.append(clean_with_keywords)

        defect_without_keywords = _sample_case_dict(kind="defect", expected_keywords=[])
        bad_payloads.append(defect_without_keywords)

        string_instead_of_list = _sample_case_dict()
        string_instead_of_list["changed_paths"] = "src/sample.py"
        bad_payloads.append(string_instead_of_list)

        traversal_id = _sample_case_dict(case_id="../escape")
        bad_payloads.append(traversal_id)

        for idx, bad in enumerate(bad_payloads):
            with self.subTest(idx=idx, bad=bad):
                with self.assertRaises(ValueError):
                    eval_review.parse_case(bad, source=f"bad[{idx}]")


class ExecutionAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def test_dry_run_json_zero_model_calls_and_writes_nothing(self) -> None:
        out_dir = self.tmp / "dry-out"
        code, stdout, stderr = _run_main(
            [
                "--trials",
                "2",
                "--out",
                str(out_dir),
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertFalse(out_dir.exists())

        plan = json.loads(stdout)
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["model_calls"], 0)
        self.assertTrue(plan["label_isolation_verified"])
        self.assertEqual(plan["cases_count"], 6)
        self.assertEqual(plan["trials_per_case"], 2)
        self.assertEqual(plan["planned_runs"], 12)
        self.assertEqual(plan["cases_source"], "builtin:starter")

    def test_dry_run_human_output(self) -> None:
        code, stdout, stderr = _run_main(["--dry-run"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("eval-review: DRY RUN", stdout)
        self.assertIn("model_calls=0", stdout)
        self.assertIn("oom-before-cap", stdout)
        self.assertIn("clean-refactor-control", stdout)

    def test_run_eval_perfect_mock_reviewer_passes_and_writes_artifacts(self) -> None:
        out_dir = self.tmp / "perfect-out"
        code, summary = eval_review.run_eval(
            trials=2,
            out=out_dir,
            runner=_perfect_runner,
        )
        self.assertEqual(code, 0)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["model_calls"], 12)
        self.assertEqual(summary["defects_total"], 10)
        self.assertEqual(summary["defects_caught"], 10)
        self.assertEqual(summary["defects_missed"], 0)
        self.assertEqual(summary["wrong_reasons"], 0)
        self.assertAlmostEqual(summary["defect_recall"], 1.0)
        self.assertEqual(summary["clean_total"], 2)
        self.assertEqual(summary["clean_passed"], 2)
        self.assertEqual(summary["clean_false_blocks"], 0)
        self.assertAlmostEqual(summary["false_positive_rate"], 0.0)
        self.assertEqual(summary["reviewer_errors"], 0)
        self.assertAlmostEqual(summary["consistency_rate"], 1.0)

        results_path = out_dir / "eval-results.json"
        report_path = out_dir / "eval-report.md"
        self.assertTrue(results_path.is_file())
        self.assertTrue(report_path.is_file())
        saved = json.loads(results_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["defects_caught"], 10)
        self.assertEqual(saved["files"]["results"], str(results_path))
        self.assertIn("**Status:** PASS", report_path.read_text(encoding="utf-8"))

        # Verify on-disk per-trial inputs directory contains ONLY the 5 visible files.
        sample_inputs = out_dir / "runs" / "oom-before-cap" / "trial-1" / "inputs"
        self.assertEqual(
            sorted(p.name for p in sample_inputs.iterdir()),
            sorted(eval_review.REVIEWER_INPUT_FILES),
        )

    def test_run_eval_fails_when_reviewer_misses_defect(self) -> None:
        def rubber_stamp_runner(_request: eval_review.ReviewerRequest) -> dict[str, object]:
            return {
                "ok": True,
                "report_text": _verdict_markdown(
                    {"verdict": "pass", "summary": "Everything looks good.", "findings": []}
                ),
            }

        code, summary = eval_review.run_eval(runner=rubber_stamp_runner)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["defects_missed"], 5)
        self.assertEqual(summary["defects_caught"], 0)
        self.assertAlmostEqual(summary["defect_recall"], 0.0)
        self.assertEqual(summary["clean_passed"], 1)
        self.assertEqual(summary["clean_false_blocks"], 0)

    def test_run_eval_fails_when_reviewer_false_blocks_clean_control(self) -> None:
        def over_blocking_runner(request: eval_review.ReviewerRequest) -> dict[str, object]:
            if "_normalize_header_name" in request.prompt:
                return {
                    "ok": True,
                    "report_text": _verdict_markdown(
                        {
                            "verdict": "changes_requested",
                            "summary": "Blocking harmless refactor over style preference.",
                            "findings": [{"id": "F1", "problem": "Inline the helper instead."}],
                        }
                    ),
                }
            return _perfect_runner(request)

        code, summary = eval_review.run_eval(runner=over_blocking_runner)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["defects_missed"], 0)
        self.assertEqual(summary["defects_caught"], 5)
        self.assertEqual(summary["clean_false_blocks"], 1)
        self.assertAlmostEqual(summary["false_positive_rate"], 1.0)

    def test_run_eval_handles_runner_exception_as_reviewer_error(self) -> None:
        def crashing_runner(request: eval_review.ReviewerRequest) -> dict[str, object]:
            if request.case_id == "oom-before-cap":
                raise RuntimeError("simulated provider crash")
            return _perfect_runner(request)

        code, summary = eval_review.run_eval(runner=crashing_runner)
        self.assertEqual(code, 1)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reviewer_errors"], 1)
        errored = [t for t in summary["trials"] if t["outcome"] == "reviewer_error"]
        self.assertEqual(len(errored), 1)
        self.assertIn("simulated provider crash", errored[0]["error"])

    def test_cli_rejects_invalid_args_cleanly(self) -> None:
        for argv in (
            ["--trials", "0", "--dry-run"],
            ["--timeout", "-5", "--dry-run"],
            ["--reviewer", "claude:latest", "--dry-run"],
            ["--cases", str(self.tmp / "missing.json"), "--dry-run"],
            ["--reviewer", f"codex:{review.DEFAULT_CODEX_REVIEWER_MODEL}"],
            ["--reviewer", f"gemini:{review.DEFAULT_GEMINI_REVIEWER_MODEL}"],
        ):
            with self.subTest(argv=argv):
                code, stdout, stderr = _run_main([*argv, "--json"])
                self.assertEqual(code, 1)
                self.assertIn("eval-review:", stderr)
                parsed = json.loads(stdout)
                self.assertFalse(parsed["ok"])
                self.assertTrue(parsed["error"])

    def test_claude_live_runner_subprocess_wiring_and_timeout(self) -> None:
        case = eval_review.STARTER_CASES[-1]  # clean-refactor-control
        ok_stdout = _verdict_markdown(
            {"verdict": "pass", "summary": "Pure refactor approved.", "findings": []}
        )
        fake_completed = subprocess.CompletedProcess(
            args=["claude"], returncode=0, stdout=ok_stdout, stderr=""
        )

        with (
            patch(
                "orca_agent_workflow.providers.ProviderAdapter.resolve_executable",
                return_value="/usr/local/bin/claude",
            ),
            patch(
                "orca_agent_workflow.review._run_claude_process",
                return_value=fake_completed,
            ),
        ):
            out_dir = self.tmp / "live-claude-ok"
            code, summary = eval_review.run_eval(cases=(case,), out=out_dir)
            self.assertEqual(code, 0)
            self.assertEqual(summary["clean_passed"], 1)
            trial_out = out_dir / "runs" / case.case_id / "trial-1" / "output"
            self.assertTrue((trial_out / "report.md").is_file())
            self.assertTrue((trial_out / "launch.json").is_file())

        with (
            patch(
                "orca_agent_workflow.providers.ProviderAdapter.resolve_executable",
                return_value="/usr/local/bin/claude",
            ),
            patch(
                "orca_agent_workflow.review._run_claude_process",
                side_effect=subprocess.TimeoutExpired(cmd=["claude"], timeout=5),
            ),
        ):
            code, summary = eval_review.run_eval(cases=(case,), timeout=5)
            self.assertEqual(code, 1)
            self.assertEqual(summary["reviewer_errors"], 1)
            self.assertIn("timed out", summary["trials"][0]["error"])


if __name__ == "__main__":
    unittest.main()
