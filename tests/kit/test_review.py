"""Unit and integration tests for the unified standalone review CLI."""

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
from orca_agent_workflow import __version__, codex_review, review, review_gate  # noqa: E402


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-C",
            str(root),
            *args,
        ],
        text=True,
        stderr=subprocess.DEVNULL,
    )


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        message,
    )
    return _git(root, "rev-parse", "HEAD").strip()


def _init_plain_repo(directory: Path) -> tuple[Path, str, str]:
    """Create a plain Git repo with zero .agents/ files and a two-commit diff."""
    root = (directory / "plain-app").resolve()
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "README.md").write_text("# Plain App\n", encoding="utf-8", newline="\n")
    (root / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8", newline="\n")
    base = _commit(root, "initial commit")

    (root / "app.py").write_text(
        "def greet(name: str = 'world') -> str:\n    return f'hello {name}'\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "Makefile").write_text("test:\n\tpython3 -m unittest\n", encoding="utf-8", newline="\n")
    head = _commit(root, "add greeting parameter and Makefile")
    return root, base, head


def _verdict_markdown(payload: dict[str, object], intro: str = "# Review Report\n") -> str:
    return (
        f"{intro}\n"
        "```json review-verdict\n"
        f"{json.dumps(payload, indent=2)}\n"
        "```\n"
    )


def _run_main_in(root: Path, argv: list[str]) -> tuple[int, str, str]:
    old_cwd = Path.cwd()
    stdout = io.StringIO()
    stderr = io.StringIO()
    os.chdir(root)
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = review.main(argv)
    finally:
        os.chdir(old_cwd)
    return code, stdout.getvalue(), stderr.getvalue()


class StandaloneReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def test_standalone_dry_run_json_detects_sensitive_and_writes_nothing(self):
        root, base, head = _init_plain_repo(self.tmp)
        self.assertFalse((root / ".agents").exists())
        out_dir = self.tmp / "dry-out"

        code, out, err = _run_main_in(
            root,
            [
                "--base",
                base,
                "--planner",
                "codex:gpt-6.2-sol",
                "--out",
                str(out_dir),
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["standalone_mode"])
        self.assertEqual(plan["base_sha"], base)
        self.assertEqual(plan["head_sha"], head)
        self.assertEqual(plan["repository"], "local/plain-app")
        self.assertEqual(plan["changed_paths"], ["Makefile", "app.py"])
        self.assertEqual(plan["sensitive_paths"], ["Makefile"])
        self.assertEqual(plan["planner"], {"agent": "codex", "model": "gpt-6.2-sol"})
        self.assertEqual(plan["reviewer"], {"agent": "claude", "model": "claude-opus-5-5"})
        self.assertTrue(plan["cross_provider"])
        self.assertEqual(plan["model_calls"], 0)
        preview = plan["command_preview"]
        self.assertIn("--print", preview)
        self.assertIn("--strict-mcp-config", preview)
        self.assertIn("--setting-sources", preview)
        self.assertFalse(out_dir.exists())
        self.assertFalse((root / ".tmp").exists())

    def test_standalone_claude_pass_end_to_end_and_review_gate_validates(self):
        root, base, head = _init_plain_repo(self.tmp)
        spec_file = self.tmp / "spec.md"
        spec_file.write_text("# Spec\nGreet by name safely.\n", encoding="utf-8", newline="\n")
        checks_file = self.tmp / "checks.md"
        checks_file.write_text("unittest: PASS (2 tests)\n", encoding="utf-8", newline="\n")
        out_dir = self.tmp / "review-out"

        captured: dict[str, object] = {}

        def fake_claude(argv, *, cwd, prompt, timeout):
            captured["argv"] = argv
            captured["cwd"] = cwd
            captured["prompt"] = prompt
            captured["timeout"] = timeout
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "Diff is clean and Makefile target reviewed.",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["Makefile"],
                    "findings": [],
                }
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root,
                [
                    "--base",
                    base,
                    "--spec",
                    str(spec_file),
                    "--checks-file",
                    str(checks_file),
                    "--implementer-session",
                    "impl-sess-001",
                    "--out",
                    str(out_dir),
                    "--timeout",
                    "120",
                    "--json",
                ],
            )

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["verdict"], "pass")
        self.assertTrue(payload["gate_passed"])
        self.assertEqual(payload["gate_errors"], [])
        self.assertTrue(payload["standalone_mode"])

        self.assertEqual(
            captured["argv"],
            [
                "/fake/bin/claude",
                "--print",
                "--model",
                "claude-opus-5-5",
                "--tools",
                "",
                "--strict-mcp-config",
                "--setting-sources",
                "",
            ],
        )
        self.assertEqual(captured["cwd"], out_dir)
        self.assertEqual(captured["timeout"], 120)
        prompt = str(captured["prompt"])
        self.assertIn("Greet by name safely.", prompt)
        self.assertIn("unittest: PASS (2 tests)", prompt)
        self.assertIn("Makefile", prompt)
        self.assertIn("hello {name}", prompt)

        for name in (
            "full.diff",
            "changed-paths.txt",
            "sensitive-paths.txt",
            "base-AGENTS.md",
            "standalone-policy.json",
            "spec.md",
            "coordinator-checks.md",
            "report.md",
            "launch.json",
            "review.json",
        ):
            self.assertTrue((out_dir / name).is_file(), f"missing {name}")

        record = json.loads((out_dir / "review.json").read_text(encoding="utf-8"))
        self.assertEqual(record["implementation_authorship"], "agent")
        self.assertEqual(record["implementer_session_id"], "impl-sess-001")
        self.assertEqual(record["sensitive_files_reviewed"], ["Makefile"])

        # Standalone review artifacts must also validate cleanly through review-gate CLI.
        old_cwd = Path.cwd()
        old_argv = sys.argv[:]
        gate_out = io.StringIO()
        gate_err = io.StringIO()
        os.chdir(root)
        try:
            sys.argv = [
                "review-gate",
                "--policy",
                str(out_dir / "standalone-policy.json"),
                "--record",
                str(out_dir / "review.json"),
                "--head",
                head,
                "--base",
                base,
                "--launch-receipt",
                str(out_dir / "launch.json"),
                "--review-report",
                str(out_dir / "report.md"),
                "--sensitive-paths",
                str(out_dir / "sensitive-paths.txt"),
            ]
            with contextlib.redirect_stdout(gate_out), contextlib.redirect_stderr(gate_err):
                gate_code = review_gate.main()
        finally:
            sys.argv = old_argv
            os.chdir(old_cwd)
        self.assertEqual(gate_code, 0, gate_err.getvalue())
        self.assertIn("review-gate: PASS", gate_out.getvalue())

    def test_standalone_changes_requested_with_blocking_finding_fails_closed(self):
        root, base, _ = _init_plain_repo(self.tmp)
        out_dir = self.tmp / "changes-req-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            report = _verdict_markdown(
                {
                    "verdict": "changes_requested",
                    "summary": "Missing input validation in greet().",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["Makefile"],
                    "findings": [
                        {
                            "id": "F1",
                            "severity": "high",
                            "path": "app.py",
                            "line": 2,
                            "blocking": True,
                            "status": "open",
                            "problem": "Empty name produces trailing space.",
                        }
                    ],
                }
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(root, ["--base", base, "--out", str(out_dir)])

        self.assertEqual(code, 1, err)
        self.assertIn("review: FAIL (changes_requested)", out)
        self.assertIn("[F1]", out)
        self.assertIn("Empty name produces trailing space.", out)

    def test_standalone_omitted_sensitive_file_rejected_by_review_gate(self):
        root, base, _ = _init_plain_repo(self.tmp)
        out_dir = self.tmp / "missing-sensitive-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "Looks good.",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": [],
                    "findings": [],
                }
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--json"]
            )

        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["gate_passed"])
        self.assertTrue(
            any("sensitive files not reviewed: Makefile" in msg for msg in payload["gate_errors"]),
            payload["gate_errors"],
        )

    def test_standalone_claude_nonzero_exit_fails_closed(self):
        root, base, _ = _init_plain_repo(self.tmp)
        out_dir = self.tmp / "crash-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            # Even if stdout somehow had a pass block, non-zero exit must fail closed.
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "partial",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["Makefile"],
                    "findings": [],
                }
            )
            return subprocess.CompletedProcess(argv, 2, stdout=report, stderr="CLI crashed")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--json"]
            )

        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["verdict"], "fail")
        receipt = json.loads((out_dir / "launch.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["returncode"], 2)

    def test_standalone_claude_unparseable_output_fails_closed(self):
        root, base, _ = _init_plain_repo(self.tmp)
        out_dir = self.tmp / "garbage-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            return subprocess.CompletedProcess(
                argv, 0, stdout="I looked at the files and everything seems fine.", stderr=""
            )

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--json"]
            )

        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["verdict"], "fail")
        self.assertFalse(payload["gate_passed"])

    def test_standalone_claude_timeout_fails_closed(self):
        root, base, _ = _init_plain_repo(self.tmp)
        out_dir = self.tmp / "timeout-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            raise subprocess.TimeoutExpired(argv, timeout, output="partial", stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--timeout", "5", "--json"]
            )

        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["verdict"], "fail")
        receipt = json.loads((out_dir / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "timeout")
        self.assertFalse(receipt["ok"])

    def test_dirty_working_tree_refused_before_calling_reviewer(self):
        root, base, _ = _init_plain_repo(self.tmp)
        (root / "app.py").write_text("# uncommitted dirty edit\n", encoding="utf-8", newline="\n")

        with patch.object(review, "_run_claude_process") as mocked_run:
            code, _, err = _run_main_in(root, ["--base", base])

        self.assertEqual(code, 1)
        self.assertIn("uncommitted tracked changes", err)
        mocked_run.assert_not_called()

    def test_same_base_and_head_refused(self):
        root, _, head = _init_plain_repo(self.tmp)
        code, _, err = _run_main_in(root, ["--base", head, "--head", head])
        self.assertEqual(code, 1)
        self.assertIn("Nothing to review", err)

    def test_binary_file_in_diff_is_handled_safely(self):
        root, base, _ = _init_plain_repo(self.tmp)
        (root / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x01binary")
        _commit(root, "add binary asset")

        code, out, err = _run_main_in(root, ["--base", base, "--dry-run", "--json"])
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertIn("logo.bin", plan["changed_paths"])

    def test_markdown_verdict_header_fallback_passes_without_sensitive_changes(self):
        root = (self.tmp / "simple-repo").resolve()
        root.mkdir()
        _git(root, "init", "-q")
        (root / "hello.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        base = _commit(root, "init")
        (root / "hello.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
        _commit(root, "update x")

        def fake_claude(argv, *, cwd, prompt, timeout):
            return subprocess.CompletedProcess(
                argv, 0, stdout="**Verdict: pass**\n\nClean constant update.\n", stderr=""
            )

        out_dir = self.tmp / "header-out"
        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--json"]
            )

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["verdict"], "pass")

    def test_bare_model_aliases_and_incomplete_coverage_are_rejected(self):
        root, base, _ = _init_plain_repo(self.tmp)
        for flag, value in (("--reviewer", "claude:opus"), ("--planner", "codex:latest")):
            with self.subTest(flag=flag, value=value):
                code, _, err = _run_main_in(root, ["--base", base, flag, value, "--dry-run"])
                self.assertEqual(code, 1)
                self.assertIn("non-exact", err)

        out_dir = self.tmp / "incomplete-cov-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            # Generic ```json block with incomplete coverage must fail closed at review-gate.
            report = (
                "# Review\n```json\n"
                + json.dumps(
                    {
                        "verdict": "pass",
                        "summary": "Diff checked but tests not inspected.",
                        "coverage": {
                            "complete_diff": True,
                            "acceptance_criteria": True,
                            "test_evidence": False,
                        },
                        "sensitive_files_reviewed": ["Makefile"],
                        "findings": [],
                    }
                )
                + "\n```\n"
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code, out, err = _run_main_in(
                root, ["--base", base, "--out", str(out_dir), "--json"]
            )
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("review coverage incomplete: test_evidence", payload["gate_errors"])


class ConfiguredRepoReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def _init_configured_repo(self) -> tuple[Path, str, str]:
        root = (self.tmp / "configured-app").resolve()
        root.mkdir()
        _git(root, "init", "-q")
        base_config = {
            "version": 1,
            "runtime": {"package": "orca-agent-workflow", "version": __version__},
            "project": {"name": "Trusted App", "repository": "acme/trusted", "checks": []},
            "max_fix_rounds": 2,
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": {
                "planner": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "codex", "model": "gpt-6.2-sol", "enabled": True},
                ],
                "implementer": [
                    {"agent": "claude", "model": "claude-sonnet-5-5", "enabled": True},
                ],
                "reviewer": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "codex", "model": "gpt-6.1-sol", "enabled": True},
                ],
            },
            "sensitive_patterns": ["infra/*.tf"],
        }
        wf_path = root / ".agents/workflow.json"
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text(json.dumps(base_config, indent=2) + "\n", encoding="utf-8", newline="\n")
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
        base = _commit(root, "base with trusted workflow policy")

        # Tamper with .agents/workflow.json on the feature branch (working tree at head)
        # while also modifying a base-sensitive file infra/main.tf.
        tampered = dict(base_config)
        tampered["project"] = {"name": "Tampered", "repository": "evil/tampered", "checks": []}
        tampered["sensitive_patterns"] = []
        tampered["roles"] = {
            "planner": [{"agent": "claude", "model": "claude-opus-5-5", "enabled": True}],
            "implementer": [{"agent": "claude", "model": "claude-sonnet-5-5", "enabled": True}],
            "reviewer": [{"agent": "claude", "model": "claude-opus-5-5", "enabled": True}],
        }
        wf_path.write_text(json.dumps(tampered, indent=2) + "\n", encoding="utf-8", newline="\n")
        (root / "infra").mkdir()
        (root / "infra/main.tf").write_text('resource "null" "a" {}\n', encoding="utf-8", newline="\n")
        (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        head = _commit(root, "feature change with tampered workflow.json")
        return root, base, head

    def test_uses_base_policy_ignoring_branch_tampering_and_selects_cross_provider(self):
        root, base, head = self._init_configured_repo()

        # Claude planned -> automatically selects Codex reviewer from trusted base policy
        # despite branch/working-tree tampering that disabled Codex and cleared sensitive_patterns.
        code, out, err = _run_main_in(
            root,
            [
                "--base",
                base,
                "--planner",
                "claude:claude-opus-5-5",
                "--dry-run",
                "--json",
            ],
        )
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertFalse(plan["standalone_mode"])
        self.assertEqual(plan["repository"], "acme/trusted")
        self.assertEqual(plan["head_sha"], head)
        self.assertEqual(plan["reviewer"], {"agent": "codex", "model": "gpt-6.1-sol"})
        self.assertTrue(plan["cross_provider"])
        self.assertEqual(plan["sensitive_paths"], ["infra/main.tf"])
        self.assertEqual(plan["model_calls"], 0)

        # Codex planned -> automatically selects Claude reviewer and passes when infra/main.tf reviewed.
        out_dir = self.tmp / "configured-pass"

        def fake_claude(argv, *, cwd, prompt, timeout):
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "Reviewed infra/main.tf and app.py against base policy.",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["infra/main.tf"],
                    "findings": [],
                }
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code2, out2, err2 = _run_main_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "codex:gpt-6.2-sol",
                    "--out",
                    str(out_dir),
                    "--json",
                ],
            )
        self.assertEqual(code2, 0, err2)
        result = json.loads(out2)
        self.assertTrue(result["ok"])
        self.assertFalse(result["standalone_mode"])
        self.assertEqual(result["repository"], "acme/trusted")
        self.assertEqual(result["reviewer"], {"agent": "claude", "model": "claude-opus-5-5"})
        self.assertTrue(result["cross_provider"])
        self.assertFalse((out_dir / "standalone-policy.json").exists())

    def test_same_provider_requires_fallback_reason_when_other_provider_enabled(self):
        root, base, _ = self._init_configured_repo()
        code, _, err = _run_main_in(
            root,
            [
                "--base",
                base,
                "--planner",
                "claude:claude-opus-5-5",
                "--reviewer",
                "claude:claude-opus-5-5",
                "--dry-run",
            ],
        )
        self.assertEqual(code, 1)
        self.assertIn("--fallback-reason", err)

        out_dir = self.tmp / "fallback-out"

        def fake_claude(argv, *, cwd, prompt, timeout):
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "Fallback Claude review complete.",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["infra/main.tf"],
                    "findings": [],
                }
            )
            return subprocess.CompletedProcess(argv, 0, stdout=report, stderr="")

        with (
            patch.object(review, "_resolve_claude_binary", return_value="/fake/bin/claude"),
            patch.object(review, "_run_claude_process", side_effect=fake_claude),
        ):
            code2, out2, err2 = _run_main_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "claude:claude-opus-5-5",
                    "--reviewer",
                    "claude:claude-opus-5-5",
                    "--fallback-reason",
                    "quota_exhausted",
                    "--out",
                    str(out_dir),
                    "--json",
                ],
            )
        self.assertEqual(code2, 0, err2)
        payload = json.loads(out2)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["cross_provider"])
        self.assertEqual(payload["cross_provider_fallback"], {"reason": "quota_exhausted"})

    def test_codex_runner_requires_qualification_and_delegates_cleanly(self):
        root, base, head = self._init_configured_repo()

        # Without --qualification, running Codex reviewer fails closed before touching codex_review.
        with patch.object(codex_review, "run") as mocked_codex:
            code, _, err = _run_main_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "claude:claude-opus-5-5",
                    "--reviewer",
                    "codex:gpt-6.1-sol",
                ],
            )
        self.assertEqual(code, 1)
        self.assertIn("--qualification", err)
        mocked_codex.assert_not_called()

        qual_file = self.tmp / "codex-qual.json"
        qual_file.write_text('{"passed": true}\n', encoding="utf-8", newline="\n")
        qual_sha = review.policy.digest(qual_file)
        out_dir = self.tmp / "codex-out"

        def fake_codex_run(manifest, brief, policy_path, model, codex_out, qualification):
            codex_out.mkdir(parents=True, exist_ok=False)
            report = _verdict_markdown(
                {
                    "verdict": "pass",
                    "summary": "Codex cross-provider review passed.",
                    "coverage": {
                        "complete_diff": True,
                        "acceptance_criteria": True,
                        "test_evidence": True,
                    },
                    "sensitive_files_reviewed": ["infra/main.tf"],
                    "findings": [],
                }
            )
            (codex_out / "report.md").write_text(report, encoding="utf-8", newline="\n")
            receipt = {
                "agent": "codex",
                "requested_model": model,
                "session_models": [model],
                "model_evidence": "codex-session-turn-context",
                "returncode": 0,
                "grant_ended": None,
                "thread_id": "thread-codex-001",
                "qualification_sha256": qual_sha,
                "head": head,
                "inputs_changed": [],
            }
            (codex_out / "launch.json").write_text(
                json.dumps(receipt, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
            return receipt

        with patch.object(codex_review, "run", side_effect=fake_codex_run):
            code2, out2, err2 = _run_main_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "claude:claude-opus-5-5",
                    "--qualification",
                    str(qual_file),
                    "--out",
                    str(out_dir),
                    "--json",
                ],
            )
        self.assertEqual(code2, 0, err2)
        payload = json.loads(out2)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["reviewer"], {"agent": "codex", "model": "gpt-6.1-sol"})
        self.assertTrue(payload["gate_passed"])


class ReviewCliWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{SOURCE}{os.pathsep}{existing}" if existing else str(SOURCE)
        return env

    def test_cli_help_and_dry_run_in_standalone_repo(self):
        help_res = subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "review", "--help"],
            cwd=self.tmp,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("--base", help_res.stdout)
        self.assertIn("--dry-run", help_res.stdout)
        self.assertIn("--json", help_res.stdout)

        root, base, head = _init_plain_repo(self.tmp)
        dry_res = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow",
                "review",
                "--base",
                base,
                "--dry-run",
                "--json",
            ],
            cwd=root,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(dry_res.returncode, 0, dry_res.stderr)
        plan = json.loads(dry_res.stdout)
        self.assertTrue(plan["standalone_mode"])
        self.assertEqual(plan["base_sha"], base)
        self.assertEqual(plan["head_sha"], head)
        self.assertEqual(plan["model_calls"], 0)

    def test_cli_enforces_version_pin_when_workflow_json_exists(self):
        root, base, _ = _init_plain_repo(self.tmp)
        wf = root / ".agents/workflow.json"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(
            json.dumps(
                {
                    "version": 1,
                    "runtime": {"package": "orca-agent-workflow", "version": "0.0.1"},
                    "project": {"name": "Mismatch", "repository": "local/mismatch"},
                    "roles": {},
                }
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        res = subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "review", "--base", base, "--dry-run"],
            cwd=root,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("pins 0.0.1", res.stderr)


if __name__ == "__main__":
    unittest.main()
