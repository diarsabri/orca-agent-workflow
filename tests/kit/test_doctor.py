"""Unit tests for doctor.py prerequisite checks, config handling, and CLI exit codes."""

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
RUNTIME = os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src")
sys.path.insert(0, RUNTIME)
from orca_agent_workflow import doctor, task_scope  # noqa: E402


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.project = self.base / "app"
        self.env = dict(
            os.environ,
            PYTHONPATH=RUNTIME,
            ORCA_AGENT_WORKFLOW_RUNTIME=RUNTIME,
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONSAFEPATH="1",
        )

    def _init_project(self, *extra_args: str) -> Path:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow",
                "init",
                "--target",
                str(self.project),
                "--name",
                "Fixture App",
                "--repository",
                "example/fixture-app",
                "--coordinator",
                "claude",
                "--apply",
                *extra_args,
            ],
            cwd=self.base,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.project

    def _run_doctor(self, root: Path, which_map: dict[str, str | None], version_info=None):
        stdout = io.StringIO()
        patches = [
            patch.object(doctor.task_scope, "project_folder", return_value=root),
            patch.object(doctor.shutil, "which", side_effect=lambda name: which_map.get(name)),
            patch.object(sys, "stdout", stdout),
        ]
        if version_info is not None:
            patches.append(patch.object(doctor.sys, "version_info", version_info))
        with patches[0], patches[1], patches[2]:
            if version_info is not None:
                with patches[3]:
                    code = doctor.main()
            else:
                code = doctor.main()
        return code, json.loads(stdout.getvalue())

    def test_healthy_project_reports_all_tools_and_exits_zero(self):
        root = self._init_project("--stack", "python", "--check", "python3 -m unittest")
        all_tools = {
            name: f"/usr/bin/{name}" for name in ("git", "orca", "claude", "codex", "docker")
        }
        code, record = self._run_doctor(root, all_tools)
        self.assertEqual(code, 0)
        self.assertTrue(record["python_supported"])
        self.assertEqual(record["executables"], {name: True for name in all_tools})
        self.assertTrue(record["contract_valid"])
        self.assertTrue(record["project_checks_configured"])
        self.assertEqual(record["problems"], [])
        self.assertEqual(record["model_calls"], 0)
        self.assertIn("not qualification", record["note"])

    def test_missing_optional_tools_still_exit_zero_while_missing_git_exits_one(self):
        root = self._init_project("--stack", "python", "--check", "python3 -m unittest")

        # Only git installed: optional tools report False, exit code remains 0.
        code, record = self._run_doctor(root, {"git": "/usr/bin/git"})
        self.assertEqual(code, 0)
        self.assertEqual(
            record["executables"],
            {"git": True, "orca": False, "claude": False, "codex": False, "docker": False},
        )
        self.assertTrue(record["contract_valid"])

        # Missing git: exit code is 1 even when every other tool and contract are healthy.
        no_git = {name: f"/usr/bin/{name}" for name in ("orca", "claude", "codex", "docker")}
        code, record = self._run_doctor(root, no_git)
        self.assertEqual(code, 1)
        self.assertFalse(record["executables"]["git"])
        self.assertTrue(record["contract_valid"])

    def test_unsupported_python_version_exits_one(self):
        root = self._init_project("--stack", "python", "--check", "python3 -m unittest")
        code, record = self._run_doctor(
            root, {"git": "/usr/bin/git"}, version_info=(3, 10, 14, "final", 0)
        )
        self.assertEqual(code, 1)
        self.assertFalse(record["python_supported"])
        self.assertTrue(record["contract_valid"])

    def test_missing_and_invalid_workflow_json_report_problems_and_exit_one(self):
        # Missing .agents/workflow.json entirely.
        empty = self.base / "empty"
        empty.mkdir()
        code, record = self._run_doctor(empty, {"git": "/usr/bin/git"})
        self.assertEqual(code, 1)
        self.assertFalse(record["contract_valid"])
        self.assertFalse(record["project_checks_configured"])
        self.assertTrue(record["problems"])

        # Malformed JSON in .agents/workflow.json.
        malformed = self.base / "malformed"
        (malformed / ".agents").mkdir(parents=True)
        (malformed / task_scope.CONFIG).write_text("{not-json", encoding="utf-8")
        code, record = self._run_doctor(malformed, {"git": "/usr/bin/git"})
        self.assertEqual(code, 1)
        self.assertFalse(record["contract_valid"])
        self.assertFalse(record["project_checks_configured"])
        self.assertTrue(record["problems"])

        # Wrong schema version.
        bad_version = self.base / "bad-version"
        (bad_version / ".agents").mkdir(parents=True)
        (bad_version / task_scope.CONFIG).write_text(
            json.dumps({"version": 99}), encoding="utf-8"
        )
        code, record = self._run_doctor(bad_version, {"git": "/usr/bin/git"})
        self.assertEqual(code, 1)
        self.assertFalse(record["contract_valid"])
        self.assertTrue(any("Unsupported .agents/workflow.json" in p for p in record["problems"]))

        # Even if check_sync returns no problems, a config load error is appended and fails.
        with patch.object(doctor.check_sync, "check", return_value=[]):
            code, record = self._run_doctor(malformed, {"git": "/usr/bin/git"})
        self.assertEqual(code, 1)
        self.assertFalse(record["contract_valid"])
        self.assertTrue(any("Invalid workflow configuration" in p for p in record["problems"]))

    def test_empty_and_invalid_project_checks_reporting(self):
        root = self._init_project("--stack", "other")
        config_path = root / task_scope.CONFIG

        # Empty checks list is structurally valid (exit 0) but flagged as unconfigured.
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["project"]["checks"] = []
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        code, record = self._run_doctor(root, {"git": "/usr/bin/git"})
        self.assertEqual(code, 0)
        self.assertTrue(record["contract_valid"])
        self.assertFalse(record["project_checks_configured"])
        self.assertEqual(record["problems"], [])

        # Blank or non-list checks fail contract validation (exit 1).
        for bad_checks in ([""], ["   "], "pytest -q"):
            with self.subTest(bad_checks=bad_checks):
                config["project"]["checks"] = bad_checks
                config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
                code, record = self._run_doctor(root, {"git": "/usr/bin/git"})
                self.assertEqual(code, 1)
                self.assertFalse(record["contract_valid"])
                self.assertFalse(record["project_checks_configured"])
                self.assertTrue(record["problems"])

    def test_cli_subprocess_exits_zero_on_healthy_repo_and_one_on_empty_folder(self):
        healthy = subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "doctor"],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        self.assertEqual(healthy.stderr, "")
        record = json.loads(healthy.stdout)
        self.assertTrue(record["contract_valid"])
        self.assertTrue(record["project_checks_configured"])
        self.assertEqual(record["model_calls"], 0)

        empty = self.base / "unconfigured"
        empty.mkdir()
        unhealthy = subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "doctor"],
            cwd=empty,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(unhealthy.returncode, 1)
        self.assertEqual(unhealthy.stderr, "")
        bad_record = json.loads(unhealthy.stdout)
        self.assertFalse(bad_record["contract_valid"])
        self.assertTrue(bad_record["problems"])


if __name__ == "__main__":
    unittest.main()
