"""Check that an interrupted wait can resume without resending an ambiguous launch."""

import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src"))
from orca_agent_workflow import resume_dispatch as resume


class ResumeDispatchTests(unittest.TestCase):
    def test_trust_wait_can_resume_for_implementer_and_reviewer(self):
        for role in ("implementer", "reviewer"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                brief = root / "brief.md"
                brief.write_text("Fixture task")
                args = Namespace(bundle=root, terminal="term_worker", run="run_fixture",
                                 title="Fixture", timeout=5, brief=brief)
                identity = {"terminal": args.terminal, "incarnation": "incarnation", "pid": 1}
                ready = (0, {"ok": True, "result": {"wait": {
                    "handle": args.terminal, "satisfied": True,
                }}})
                blocked = (1, {"ok": True, "result": {"wait": {
                    "handle": args.terminal, "satisfied": False,
                    "blockedReason": "agent-trust-workspace",
                }}})
                fake_scope = SimpleNamespace(root=root, data={"role": role})
                with (
                    patch.object(resume.sys, "platform", "darwin"),
                    patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                    patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                    patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                    patch.object(resume.task_scope, "project_root", return_value=root),
                    patch.object(resume, "exact_client", return_value=identity),
                    patch.object(resume, "orca", side_effect=[
                        blocked, KeyboardInterrupt, ready,
                        subprocess.TimeoutExpired("worker-start", 90),
                    ]) as cli,
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        resume.dispatch(args)
                    self.assertFalse((root / "dispatch-attempt.json").exists())
                    with self.assertRaisesRegex(ValueError, "outcome uncertain"):
                        resume.dispatch(args)
                    self.assertTrue((root / "dispatch-attempt.json").exists())
                    with self.assertRaisesRegex(ValueError, "already started"):
                        resume.dispatch(args)
                    self.assertEqual(sum(
                        call.args[1:3] == ("orchestration", "worker-start")
                        for call in cli.call_args_list
                    ), 1)

    def test_trust_wait_backs_off_without_spinning_and_skips_sleep_when_expired(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            brief = root / "brief.md"
            brief.write_text("Fixture task")
            args = Namespace(
                bundle=root,
                terminal="term_worker",
                run="run_fixture",
                title="Fixture",
                timeout=5,
                brief=brief,
            )
            identity = {"terminal": args.terminal, "incarnation": "incarnation", "pid": 1}
            blocked = (
                1,
                {
                    "ok": True,
                    "result": {
                        "wait": {
                            "handle": args.terminal,
                            "satisfied": False,
                            "blockedReason": "agent-trust-workspace",
                        }
                    },
                },
            )
            ready = (
                0,
                {"ok": True, "result": {"wait": {"handle": args.terminal, "satisfied": True}}},
            )
            started = (0, {"ok": True, "result": {"dispatchId": "ctx_abc"}})
            fake_scope = SimpleNamespace(root=root, data={"role": "implementer"})
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", return_value=identity),
                patch.object(resume, "orca", side_effect=[blocked, blocked, ready, started]),
                patch.object(resume.time, "sleep") as sleep,
            ):
                resume.dispatch(args)
            self.assertEqual(sleep.call_count, 2)
            for call in sleep.call_args_list:
                self.assertGreater(call.args[0], 0)
                self.assertLessEqual(call.args[0], 0.5)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            brief = root / "brief.md"
            brief.write_text("Fixture task")
            args = Namespace(
                bundle=root,
                terminal="term_worker",
                run="run_fixture",
                title="Fixture",
                timeout=1,
                brief=brief,
            )
            identity = {"terminal": args.terminal, "incarnation": "incarnation", "pid": 1}
            fake_scope = SimpleNamespace(root=root, data={"role": "implementer"})
            # deadline = 100 + 1 = 101; after blocked wait monotonic is already past 101
            times = iter([100.0, 100.1, 100.2, 101.5, 101.6])
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", return_value=identity),
                patch.object(resume, "orca", side_effect=[blocked]),
                patch.object(resume.time, "monotonic", side_effect=lambda: next(times)),
                patch.object(resume.time, "sleep") as sleep,
            ):
                with self.assertRaisesRegex(ValueError, "Timed out"):
                    resume.dispatch(args)
            sleep.assert_not_called()

    def test_orca_invalid_json_includes_stderr_and_stdout_snippet(self):
        completed = subprocess.CompletedProcess(
            ["orca"], 2, stdout="partial stdout output", stderr="daemon connection refused"
        )
        with patch.object(resume.subprocess, "run", return_value=completed):
            with self.assertRaises(ValueError) as ctx:
                resume.orca("/usr/bin/orca", "terminal", "show")
        message = str(ctx.exception)
        self.assertIn("rc=2", message)
        self.assertIn("daemon connection refused", message)
        self.assertIn("partial stdout output", message)
