"""Check that an interrupted wait can resume without resending an ambiguous launch."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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

    def test_orca_parses_json_passes_local_flags_and_handles_empty_or_long_errors(self):
        ok = subprocess.CompletedProcess(
            ["orca"], 0, stdout='{"ok": true, "result": {"ready": true}}', stderr=""
        )
        with patch.object(resume.subprocess, "run", return_value=ok) as run:
            code, payload = resume.orca("/usr/bin/orca", "terminal", "show", timeout=45)
        self.assertEqual(code, 0)
        self.assertEqual(payload, {"ok": True, "result": {"ready": True}})
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/orca", "terminal", "show", "--environment", "local", "--json"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 45)

        nonzero = subprocess.CompletedProcess(
            ["orca"], 1, stdout='{"ok": false, "error": {"code": "timeout"}}', stderr=""
        )
        with patch.object(resume.subprocess, "run", return_value=nonzero):
            code, payload = resume.orca("/usr/bin/orca", "terminal", "wait")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])

        empty = subprocess.CompletedProcess(["orca"], 7, stdout="   ", stderr="  ")
        with patch.object(resume.subprocess, "run", return_value=empty):
            with self.assertRaises(ValueError) as ctx:
                resume.orca("/usr/bin/orca", "terminal", "show")
        self.assertIn("(rc=7)", str(ctx.exception))
        self.assertNotIn("stderr=", str(ctx.exception))
        self.assertNotIn("stdout=", str(ctx.exception))

        long_err = subprocess.CompletedProcess(
            ["orca"], 1, stdout="X" * 450, stderr="E" * 450
        )
        with patch.object(resume.subprocess, "run", return_value=long_err):
            with self.assertRaises(ValueError) as ctx:
                resume.orca("/usr/bin/orca", "terminal", "show")
        msg = str(ctx.exception)
        self.assertIn("E" * 300, msg)
        self.assertNotIn("E" * 301, msg)
        self.assertIn("X" * 300, msg)
        self.assertNotIn("X" * 301, msg)

    def test_exact_client_accepts_matching_live_claude_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "repo"
            bundle = base / "bundle"
            root.mkdir()
            bundle.mkdir()
            scope = SimpleNamespace(
                root=root,
                sha="a" * 64,
                data={"head": "b" * 40},
                live=MagicMock(),
            )
            args = Namespace(terminal="term_worker")
            controller = {
                "state": "running",
                "terminal": "term_worker",
                "manifest_sha256": scope.sha,
                "head": scope.data["head"],
                "bundle": str(bundle),
                "pid": 4242,
                "started_at": 1700000000.0,
            }
            reply = (
                0,
                {
                    "ok": True,
                    "result": {
                        "terminal": {
                            "handle": "term_worker",
                            "agentIdentity": "claude",
                            "connected": True,
                            "writable": True,
                            "incarnationId": "inc_worker_1",
                            "worktreePath": str(root),
                        }
                    },
                },
            )
            with (
                patch.object(resume.task_scope, "controller_status", return_value=controller),
                patch.object(resume.os, "kill") as kill,
                patch.object(resume, "orca", return_value=reply) as orca_cli,
            ):
                identity = resume.exact_client(bundle, scope, args, "/usr/bin/orca")
            scope.live.assert_called_once_with()
            kill.assert_called_once_with(4242, 0)
            orca_cli.assert_called_once_with(
                "/usr/bin/orca", "terminal", "show", "--terminal", "term_worker"
            )
            self.assertEqual(
                identity,
                {
                    "terminal": "term_worker",
                    "incarnation": "inc_worker_1",
                    "started_at": 1700000000.0,
                    "pid": 4242,
                    "manifest_sha256": scope.sha,
                },
            )

    def test_exact_client_rejects_scope_controller_pid_and_terminal_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "repo"
            other_root = base / "other-repo"
            bundle = base / "bundle"
            root.mkdir()
            other_root.mkdir()
            bundle.mkdir()
            args = Namespace(terminal="term_worker")

            def make_scope(live_effect=None):
                return SimpleNamespace(
                    root=root,
                    sha="a" * 64,
                    data={"head": "b" * 40},
                    live=MagicMock(side_effect=live_effect),
                )

            base_controller = {
                "state": "running",
                "terminal": "term_worker",
                "manifest_sha256": "a" * 64,
                "head": "b" * 40,
                "bundle": str(bundle),
                "pid": 4242,
                "started_at": 1700000000.0,
            }
            base_terminal = {
                "handle": "term_worker",
                "agentIdentity": "claude",
                "connected": True,
                "writable": True,
                "incarnationId": "inc_worker_1",
                "worktreePath": str(root),
            }

            # Ended scope must fail before consulting controller or Orca.
            with (
                patch.object(resume.task_scope, "controller_status") as status,
                patch.object(resume, "orca") as orca_cli,
            ):
                with self.assertRaises(resume.task_scope.ScopeEnded):
                    resume.exact_client(
                        bundle,
                        make_scope(resume.task_scope.ScopeEnded("revoked")),
                        args,
                        "/usr/bin/orca",
                    )
                status.assert_not_called()
                orca_cli.assert_not_called()

            # Controller state / metadata drift.
            for field, bad_value in (
                ("state", "exited"),
                ("terminal", "term_other"),
                ("manifest_sha256", "c" * 64),
                ("head", "d" * 40),
                ("bundle", str(base / "other-bundle")),
            ):
                mutated = dict(base_controller, **{field: bad_value})
                with (
                    self.subTest(controller_drift=field),
                    patch.object(resume.task_scope, "controller_status", return_value=mutated),
                    patch.object(resume.os, "kill") as kill,
                ):
                    with self.assertRaisesRegex(ValueError, "no longer matches"):
                        resume.exact_client(bundle, make_scope(), args, "/usr/bin/orca")
                    kill.assert_not_called()

            # Missing or invalid PID (including bool, which is an int subclass).
            for bad_pid in (None, 0, -1, "4242", True):
                mutated = dict(base_controller, pid=bad_pid)
                with (
                    self.subTest(bad_pid=bad_pid),
                    patch.object(resume.task_scope, "controller_status", return_value=mutated),
                    patch.object(resume.os, "kill") as kill,
                ):
                    with self.assertRaisesRegex(ValueError, "Missing scoped client PID"):
                        resume.exact_client(bundle, make_scope(), args, "/usr/bin/orca")
                    kill.assert_not_called()

            # Dead PID propagates ProcessLookupError before contacting Orca.
            with (
                patch.object(resume.task_scope, "controller_status", return_value=base_controller),
                patch.object(resume.os, "kill", side_effect=ProcessLookupError("no such process")),
                patch.object(resume, "orca") as orca_cli,
            ):
                with self.assertRaises(ProcessLookupError):
                    resume.exact_client(bundle, make_scope(), args, "/usr/bin/orca")
                orca_cli.assert_not_called()

            # Orca terminal show mismatch cases.
            terminal_cases = [
                ("nonzero_rc", (1, {"ok": True, "result": {"terminal": base_terminal}})),
                ("not_ok", (0, {"ok": False, "result": {"terminal": base_terminal}})),
                ("wrong_handle", (0, {"ok": True, "result": {"terminal": {**base_terminal, "handle": "term_other"}}})),
                ("wrong_agent", (0, {"ok": True, "result": {"terminal": {**base_terminal, "agentIdentity": "codex"}}})),
                ("disconnected", (0, {"ok": True, "result": {"terminal": {**base_terminal, "connected": False}}})),
                ("readonly", (0, {"ok": True, "result": {"terminal": {**base_terminal, "writable": False}}})),
                ("missing_incarnation", (0, {"ok": True, "result": {"terminal": {**base_terminal, "incarnationId": ""}}})),
                ("wrong_worktree", (0, {"ok": True, "result": {"terminal": {**base_terminal, "worktreePath": str(other_root)}}})),
            ]
            for name, reply in terminal_cases:
                with (
                    self.subTest(terminal_drift=name),
                    patch.object(resume.task_scope, "controller_status", return_value=base_controller),
                    patch.object(resume.os, "kill"),
                    patch.object(resume, "orca", return_value=reply),
                ):
                    with self.assertRaisesRegex(ValueError, "expected live Claude terminal"):
                        resume.exact_client(bundle, make_scope(), args, "/usr/bin/orca")

    def test_dispatch_rejects_environment_intent_terminal_and_brief_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "repo"
            bundle = base / "bundle"
            root.mkdir()
            bundle.mkdir()
            brief = base / "brief.md"
            brief.write_text("Original brief\n", encoding="utf-8")
            args = Namespace(
                bundle=bundle,
                terminal="term_worker",
                run="run_fixture",
                title="Fixture",
                timeout=5,
                brief=brief,
            )
            fake_scope = SimpleNamespace(root=root, data={"role": "implementer"})

            # Non-macOS platform.
            with patch.object(resume.sys, "platform", "linux"):
                with self.assertRaisesRegex(ValueError, "macOS Claude terminals"):
                    resume.dispatch(args)

            # Missing orca binary.
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value=None),
            ):
                with self.assertRaisesRegex(ValueError, "Install the local Orca CLI"):
                    resume.dispatch(args)

            # Missing coordinator handle or coordinator == target terminal.
            for env_val in ("", "term_worker"):
                env = {k: v for k, v in os.environ.items() if k != "ORCA_TERMINAL_HANDLE"}
                if env_val:
                    env["ORCA_TERMINAL_HANDLE"] = env_val
                with (
                    self.subTest(coordinator=env_val),
                    patch.object(resume.sys, "platform", "darwin"),
                    patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                    patch.dict(resume.os.environ, env, clear=True),
                ):
                    with self.assertRaisesRegex(ValueError, "owning Orca coordinator"):
                        resume.dispatch(args)

            # Wrong checkout root.
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=base / "other"),
            ):
                with self.assertRaisesRegex(ValueError, "scoped task checkout"):
                    resume.dispatch(args)

            # Pre-existing dispatch-intent.json with mismatched content.
            identity = {"terminal": "term_worker", "incarnation": "inc_1", "pid": 42}
            (bundle / "dispatch-intent.json").write_text(
                json.dumps({"different": True}), encoding="utf-8"
            )
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", return_value=identity),
            ):
                with self.assertRaisesRegex(ValueError, "original dispatch intent differs"):
                    resume.dispatch(args)
            (bundle / "dispatch-intent.json").unlink()

            # Terminal incarnation drift during wait loop.
            drifted_identity = {**identity, "incarnation": "inc_2"}
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", side_effect=[identity, drifted_identity]),
                patch.object(sys, "stderr", io.StringIO()),
            ):
                with self.assertRaisesRegex(ValueError, "scoped terminal changed while waiting"):
                    resume.dispatch(args)
            (bundle / "dispatch-intent.json").unlink()

            # Brief mutated on disk after readiness before dispatch.
            def mutate_brief_and_ready(*_args, **_kwargs):
                brief.write_text("Tampered brief\n", encoding="utf-8")
                return (
                    0,
                    {"ok": True, "result": {"wait": {"handle": "term_worker", "satisfied": True}}},
                )

            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", return_value=identity),
                patch.object(resume, "orca", side_effect=mutate_brief_and_ready),
                patch.object(sys, "stderr", io.StringIO()),
            ):
                with self.assertRaisesRegex(ValueError, "terminal or brief changed while waiting"):
                    resume.dispatch(args)
            self.assertFalse((bundle / "dispatch-attempt.json").exists())
            (bundle / "dispatch-intent.json").unlink()

            # Unexpected blockedReason and mismatched readiness handle.
            for wait_reply, pattern in (
                (
                    (
                        1,
                        {
                            "ok": True,
                            "result": {
                                "wait": {
                                    "handle": "term_worker",
                                    "satisfied": False,
                                    "blockedReason": "permission-prompt",
                                }
                            },
                        },
                    ),
                    "waiting for permission-prompt",
                ),
                (
                    (
                        0,
                        {"ok": True, "result": {"wait": {"handle": "term_other", "satisfied": True}}},
                    ),
                    "different or blocked terminal",
                ),
                (
                    (1, {"ok": False, "error": {"code": "daemon_down"}}),
                    "readiness could not be verified",
                ),
            ):
                with (
                    self.subTest(pattern=pattern),
                    patch.object(resume.sys, "platform", "darwin"),
                    patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                    patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                    patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                    patch.object(resume.task_scope, "project_root", return_value=root),
                    patch.object(resume, "exact_client", return_value=identity),
                    patch.object(resume, "orca", return_value=wait_reply),
                    patch.object(sys, "stderr", io.StringIO()),
                ):
                    with self.assertRaisesRegex(ValueError, pattern):
                        resume.dispatch(args)
                (bundle / "dispatch-intent.json").unlink()

            # worker-start returns ok=False -> receipt is still written, raises ValueError.
            ready = (
                0,
                {"ok": True, "result": {"wait": {"handle": "term_worker", "satisfied": True}}},
            )
            failed_start = (1, {"ok": False, "error": {"code": "dispatch_rejected"}})
            with (
                patch.object(resume.sys, "platform", "darwin"),
                patch.object(resume.shutil, "which", return_value="/usr/bin/orca"),
                patch.dict(resume.os.environ, ORCA_TERMINAL_HANDLE="term_coordinator"),
                patch.object(resume.task_scope, "Scope", return_value=fake_scope),
                patch.object(resume.task_scope, "project_root", return_value=root),
                patch.object(resume, "exact_client", return_value=identity),
                patch.object(resume, "orca", side_effect=[ready, failed_start]),
                patch.object(sys, "stdout", io.StringIO()),
                patch.object(sys, "stderr", io.StringIO()),
            ):
                with self.assertRaisesRegex(ValueError, "Orca did not confirm the dispatch"):
                    resume.dispatch(args)
            self.assertEqual(
                json.loads((bundle / "dispatch-receipt.json").read_text(encoding="utf-8")),
                failed_start[1],
            )

    def test_main_cli_argument_validation_and_exit_codes(self):
        base_argv = [
            "resume-dispatch",
            "--bundle",
            "/example/bundle",
            "--terminal",
            "term_worker",
            "--run",
            "run_fixture",
            "--brief",
            "/example/brief.md",
            "--title",
            "Fixture",
        ]

        # Non-positive timeout exits 2 via parser.error.
        for bad_timeout in ("0", "-5"):
            stderr = io.StringIO()
            with (
                self.subTest(bad_timeout=bad_timeout),
                patch.object(sys, "argv", [*base_argv, "--timeout", bad_timeout]),
                patch.object(sys, "stderr", stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    resume.main()
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--timeout must be positive", stderr.getvalue())

        # Missing required argument exits 2.
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", ["resume-dispatch", "--bundle", "/example/bundle"]),
            patch.object(sys, "stderr", stderr),
        ):
            with self.assertRaises(SystemExit) as ctx:
                resume.main()
        self.assertEqual(ctx.exception.code, 2)

        # Successful dispatch returns 0.
        with (
            patch.object(sys, "argv", [*base_argv, "--timeout", "10"]),
            patch.object(resume, "dispatch") as dispatch,
        ):
            self.assertEqual(resume.main(), 0)
        dispatch.assert_called_once()
        parsed = dispatch.call_args.args[0]
        self.assertEqual(parsed.terminal, "term_worker")
        self.assertEqual(parsed.timeout, 10)

        # Dispatch errors exit 1 with clean message on stderr.
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", base_argv),
            patch.object(resume, "dispatch", side_effect=ValueError("synthetic failure")),
            patch.object(sys, "stderr", stderr),
        ):
            with self.assertRaises(SystemExit) as ctx:
                resume.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("resume-dispatch: synthetic failure", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
