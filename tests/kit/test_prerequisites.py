"""Check Orca readiness without installing software or starting any sessions."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "prerequisite_helper", ROOT / "skills/setup-orca-workflow/scripts/adopt.py"
)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class PrerequisiteTests(unittest.TestCase):
    def test_missing_orca_reports_required_dependency_and_install_guidance(self):
        with (
            patch.object(helper.shutil, "which", return_value=None),
            patch.object(helper.subprocess, "run") as run,
        ):
            result = helper.prerequisites(True)
        self.assertFalse(result["ready_for_orca_tasks"])
        self.assertTrue(result["orca"]["required"])
        self.assertEqual(result["orca"]["runtime"], "not_installed")
        self.assertIn("stablyai/orca", result["orca"]["repository"])
        self.assertIn("stablyai/orca/orca", result["orca"]["macos_install_command"])
        run.assert_not_called()

    def test_installed_binary_is_not_treated_as_runtime_readiness(self):
        with (
            patch.object(helper.shutil, "which", return_value="/example/orca"),
            patch.object(helper.subprocess, "run") as run,
        ):
            result = helper.prerequisites()
        self.assertTrue(result["orca"]["installed"])
        self.assertEqual(result["orca"]["runtime"], "not_checked")
        self.assertFalse(result["ready_for_orca_tasks"])
        run.assert_not_called()

    def test_ready_runtime_requires_success_and_explicit_reachability(self):
        response = {
            "ok": True,
            "result": {
                "runtime": {"state": "ready", "reachable": True, "private_extra": "do-not-echo"}
            },
        }
        complete = subprocess.CompletedProcess([], 0, json.dumps(response), "")
        with (
            patch.object(helper.shutil, "which", return_value="/example/orca"),
            patch.object(helper.subprocess, "run", return_value=complete) as run,
        ):
            result = helper.prerequisites(True)
        self.assertTrue(result["ready_for_orca_tasks"])
        self.assertNotIn("do-not-echo", json.dumps(result))
        self.assertEqual(run.call_args.args[0], ["/example/orca", "status", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_unavailable_failed_and_malformed_status_never_report_ready(self):
        responses = [
            subprocess.CompletedProcess(
                [],
                0,
                json.dumps(
                    {"ok": True, "result": {"runtime": {"state": "ready", "reachable": False}}}
                ),
                "",
            ),
            subprocess.CompletedProcess(
                [],
                1,
                json.dumps(
                    {"ok": True, "result": {"runtime": {"state": "ready", "reachable": True}}}
                ),
                "",
            ),
            subprocess.CompletedProcess([], 0, json.dumps({"ok": False}), ""),
            subprocess.CompletedProcess([], 0, "[]", ""),
            subprocess.CompletedProcess([], 0, "not JSON", ""),
        ]
        for complete in responses:
            with (
                self.subTest(status=complete.stdout),
                patch.object(helper.shutil, "which", return_value="/example/orca"),
                patch.object(helper.subprocess, "run", return_value=complete),
            ):
                result = helper.prerequisites(True)
                self.assertFalse(result["ready_for_orca_tasks"])
                self.assertEqual(result["orca"]["runtime"], "unavailable")

    def test_timeout_or_process_failure_reports_action_without_mutation(self):
        for error in (subprocess.TimeoutExpired(["orca"], 15), OSError("synthetic failure")):
            with (
                self.subTest(error=error),
                patch.object(helper.shutil, "which", return_value="/example/orca"),
                patch.object(helper.subprocess, "run", side_effect=error) as run,
            ):
                result = helper.prerequisites(True)
                self.assertFalse(result["ready_for_orca_tasks"])
                self.assertIn("Open Orca", result["orca"]["next"])
                self.assertEqual(run.call_count, 1)

    def test_cli_returns_failure_for_missing_prerequisite(self):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["adopt.py", "prerequisites", "--check-runtime"]),
            patch.object(helper.shutil, "which", return_value=None),
            redirect_stdout(output),
        ):
            code = helper.main()
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output.getvalue())["ready_for_orca_tasks"])

    def test_windows_adopt_refuses_batch_launchers_and_trailing_dot_variants(self):
        for launcher in (
            r"C:\Orca\orca.cmd",
            r"C:\Orca\orca.BAT",
            r"C:\Orca\orca.cmd.",
            r"C:\Orca\orca.bat ",
        ):
            with (
                self.subTest(launcher=launcher),
                patch.object(helper, "WINDOWS", True),
                patch.object(helper.shutil, "which", return_value=launcher),
                patch.object(helper.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "batch launcher"):
                    helper.prerequisites(True)
                run.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            batch_dir = base / "batch"
            native_dir = base / "native"
            batch_dir.mkdir()
            native_dir.mkdir()
            (batch_dir / "orca.cmd").write_text("@echo off\r\n")
            (native_dir / "orca.exe").write_bytes(b"native")
            with (
                patch.object(helper, "WINDOWS", True),
                patch.dict(os.environ, {"PATH": os.pathsep.join([str(batch_dir), str(native_dir)])}),
                patch.object(helper.subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(ValueError, "batch launcher"):
                    helper.orca_executable()
                run.assert_not_called()

    def test_windows_adopt_avoids_cwd_shadowing_and_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            decoy_cwd = base / "cwd"
            outside = base / "outside"
            decoy_cwd.mkdir()
            outside.mkdir()
            (decoy_cwd / "orca.exe").write_bytes(b"decoy")
            (outside / "orca.exe").write_bytes(b"real")
            old_cwd = Path.cwd()
            os.chdir(decoy_cwd)
            try:
                with (
                    patch.object(helper, "WINDOWS", True),
                    patch.dict(os.environ, {"PATH": os.pathsep.join(["", ".", str(outside)])}),
                ):
                    self.assertEqual(helper.orca_executable(), str(outside / "orca.exe"))
                with (
                    patch.object(helper, "WINDOWS", True),
                    patch.dict(os.environ, {"PATH": os.pathsep.join(["", "."])}),
                ):
                    self.assertIsNone(helper.orca_executable())
            finally:
                os.chdir(old_cwd)

    def test_bootstrap_guards_against_missing_orca_before_open(self):
        initial = {
            "orca": {"installed": True, "app_running": False},
            "ready_for_orca_tasks": False,
        }
        after = {
            "orca": {"installed": False, "app_running": None},
            "ready_for_orca_tasks": False,
        }
        with (
            patch.object(helper, "prerequisites", side_effect=[initial, after]),
            patch.object(helper, "orca_executable", return_value=None),
            patch.object(helper.subprocess, "run") as run,
        ):
            result = helper.bootstrap(True)
        self.assertFalse(result["ready_for_orca_tasks"])
        self.assertEqual(result["actions"], [])
        self.assertTrue(result["remaining_steps"])
        self.assertIn("not available on PATH", result["remaining_steps"][0])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
