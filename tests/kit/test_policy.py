"""Unit and integration tests for shared policy and Orca CLI JSON helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src"))
from orca_agent_workflow import orca_client, policy, task_scope  # noqa: E402


def sample_config(**overrides: object) -> dict[str, object]:
    config: dict[str, object] = {
        "version": 1,
        "runtime": {"package": "orca-agent-workflow", "version": "0.0.0"},
        "project": {"name": "Example", "repository": "example/app", "checks": []},
        "reviewer_provider_differs_from_planner": "preferred",
        "roles": {
            "implementer": [{"agent": "claude", "model": "claude-sonnet-5-5", "enabled": True}],
            "reviewer": [{"agent": "codex", "model": "gpt-5.4", "enabled": True}],
        },
        "sensitive_patterns": ["infra/*.tf", "Custom.Config"],
    }
    config.update(overrides)
    return config


class PolicyTests(unittest.TestCase):
    def _git(self, root: Path, *args: str) -> str:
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

    def _commit(self, root: Path, message: str) -> str:
        self._git(root, "add", "-A")
        self._git(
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
        return self._git(root, "rev-parse", "HEAD").strip()

    def test_digest_and_digest_bytes(self):
        payload = b"trusted policy bytes\n"
        expected = hashlib.sha256(payload).hexdigest()
        self.assertEqual(policy.digest_bytes(payload), expected)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sample.bin"
            target.write_bytes(payload)
            self.assertEqual(policy.digest(target), expected)

    def test_load_config_valid_and_invalid_shapes(self):
        cfg = sample_config()
        parsed = policy.load_config(json.dumps(cfg).encode("utf-8"))
        self.assertEqual(parsed, cfg)

        minimal = sample_config()
        del minimal["sensitive_patterns"]
        self.assertEqual(policy.load_config(json.dumps(minimal).encode("utf-8")), minimal)

        bad_payloads = [
            b"{not json",
            b"[]",
            json.dumps(sample_config(version=2)).encode(),
            json.dumps(sample_config(version=True)).encode(),
            json.dumps(sample_config(project="example/app")).encode(),
            json.dumps(sample_config(project={"name": "No repo"})).encode(),
            json.dumps(sample_config(roles=[])).encode(),
            json.dumps(sample_config(runtime=None)).encode(),
            json.dumps(sample_config(sensitive_patterns="Makefile")).encode(),
            json.dumps(sample_config(sensitive_patterns=[""])).encode(),
            json.dumps(sample_config(sensitive_patterns=[123])).encode(),
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(ValueError):
                    policy.load_config(raw)

    def test_roles_policy_shape_and_defaults(self):
        cfg = sample_config()
        view = policy.roles_policy(cfg)
        self.assertEqual(
            view,
            {
                "version": 2,
                "repository": "example/app",
                "max_fix_rounds": 2,
                "reviewer_provider_differs_from_planner": "preferred",
                "roles": cfg["roles"],
            },
        )
        cfg_custom = sample_config(max_fix_rounds=4, reviewer_provider_differs_from_planner="required")
        custom_view = policy.roles_policy(cfg_custom)
        self.assertEqual(custom_view["max_fix_rounds"], 4)
        self.assertEqual(custom_view["reviewer_provider_differs_from_planner"], "required")

    def test_base_config_and_try_base_config_with_real_git_repo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self._git(root, "init", "-q")

            # Commit 1: repository before adopting .agents/workflow.json
            (root / "README.md").write_text("# Example\n", encoding="utf-8")
            sha_without = self._commit(root, "initial without workflow config")

            self.assertIsNone(policy.try_base_config(root, sha_without))
            with self.assertRaisesRegex(ValueError, "Cannot read .agents/workflow.json"):
                policy.base_config(root, sha_without)

            # Commit 2: valid .agents/workflow.json committed
            committed_cfg = sample_config(max_fix_rounds=3)
            committed_bytes = (json.dumps(committed_cfg, indent=2) + "\n").encode("utf-8")
            workflow_file = root / policy.CONFIG
            workflow_file.parent.mkdir(parents=True, exist_ok=True)
            workflow_file.write_bytes(committed_bytes)
            sha_valid = self._commit(root, "add workflow config")

            # Working-tree mutation must never influence base_config or try_base_config.
            workflow_file.write_text('{"version": 999}\n', encoding="utf-8")

            self.assertEqual(policy.git_show(root, sha_valid, policy.CONFIG), committed_bytes)
            found = policy.try_base_config(root, sha_valid)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found, (committed_bytes, committed_cfg))
            self.assertEqual(policy.base_config(root, sha_valid), (committed_bytes, committed_cfg))

            # Commit 3: malformed .agents/workflow.json must raise (not return None)
            workflow_file.write_text('{"version": 999}\n', encoding="utf-8")
            sha_invalid = self._commit(root, "malformed workflow config")
            with self.assertRaisesRegex(ValueError, "Unsupported .agents/workflow.json"):
                policy.try_base_config(root, sha_invalid)
            with self.assertRaisesRegex(ValueError, "Unsupported .agents/workflow.json"):
                policy.base_config(root, sha_invalid)

            # Non-SHA refs are rejected up front.
            for bad_ref in ("HEAD", "main", "abc123", "A" * 40, ""):
                with self.subTest(bad_ref=bad_ref):
                    with self.assertRaisesRegex(ValueError, "full commit SHA"):
                        policy.try_base_config(root, bad_ref)
                    with self.assertRaisesRegex(ValueError, "full commit SHA"):
                        policy.base_config(root, bad_ref)

    def test_sensitive_patterns_is_sensitive_and_sensitive_paths(self):
        defaults = policy.sensitive_patterns()
        self.assertIn("pyproject.toml", defaults)
        self.assertIn("dockerfile*", defaults)

        cfg = sample_config(sensitive_patterns=["Infra/*.TF", "Custom.Config"])
        merged_from_dict = policy.sensitive_patterns(cfg)
        self.assertIn("infra/*.tf", merged_from_dict)
        self.assertIn("custom.config", merged_from_dict)
        self.assertEqual(
            policy.sensitive_patterns(["Infra/*.TF", "Custom.Config"]),
            merged_from_dict,
        )

        # Default matching without explicit patterns argument.
        self.assertTrue(policy.is_sensitive("MAKEFILE"))
        self.assertTrue(policy.is_sensitive("packages/service/Dockerfile.worker"))
        self.assertTrue(policy.is_sensitive("deploy/prod.sh"))
        self.assertFalse(policy.is_sensitive("src/app/routes.py"))

        # Custom pattern matching: basename vs slash-qualified full path, case-insensitive.
        self.assertTrue(policy.is_sensitive("infra/main.tf", merged_from_dict))
        self.assertFalse(policy.is_sensitive("other/main.tf", merged_from_dict))
        self.assertTrue(policy.is_sensitive("nested/custom.config", merged_from_dict))
        self.assertTrue(policy.is_sensitive("nested/CUSTOM.CONFIG", ["Custom.Config"]))

        candidates = [
            "src/app.py",
            "pyproject.toml",
            "infra/network.tf",
            "docs/readme.md",
            "nested/Custom.Config",
        ]
        self.assertEqual(
            policy.sensitive_paths(candidates, merged_from_dict),
            ["pyproject.toml", "infra/network.tf", "nested/Custom.Config"],
        )
        self.assertEqual(policy.sensitive_paths(candidates), ["pyproject.toml"])

        # Invalid sensitive_patterns argument or invalid sensitive.json file raises ValueError.
        with self.assertRaises(ValueError):
            policy.sensitive_patterns({"sensitive_patterns": "not-a-list"})
        with self.assertRaises(ValueError):
            policy.sensitive_patterns({"sensitive_patterns": [""]})
        with tempfile.TemporaryDirectory() as directory:
            bad_file = Path(directory) / "sensitive.json"
            bad_file.write_text('{"patterns": []}', encoding="utf-8")
            with self.assertRaises(ValueError):
                policy.sensitive_patterns(sensitive_file=bad_file)

    def test_project_root_and_project_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            repo = base / "repo"
            nested = repo / "a" / "b"
            nested.mkdir(parents=True)
            self._git(repo, "init", "-q")

            self.assertEqual(policy.project_root(repo), repo)
            self.assertEqual(policy.project_root(nested), repo)

            outside = base / "not-a-repo"
            outside.mkdir()
            with self.assertRaisesRegex(ValueError, "Git checkout"):
                policy.project_root(outside)

            previous = Path.cwd()
            try:
                os.chdir(outside)
                self.assertEqual(policy.project_folder(), outside)
                os.chdir(nested)
                self.assertEqual(policy.project_folder(), repo)
            finally:
                os.chdir(previous)

    def test_standalone_task_scope_policy_and_orca_fallbacks_under_python_I_S(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory).resolve()
            shutil.copyfile(task_scope.SELF, bundle / "task_scope.py")
            shutil.copyfile(policy.SENSITIVE_FILE, bundle / "sensitive.json")
            probe = (
                "import importlib.util, json, subprocess, sys\n"
                "from pathlib import Path\n"
                "spec = importlib.util.spec_from_file_location('ts_alone', sys.argv[1])\n"
                "ts = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(ts)\n"
                "assert ts._policy is None\n"
                "assert ts._orca_client is None\n"
                "assert ts._executables is None\n"
                "raw = json.dumps({'version': 1, 'runtime': {}, 'project': {'repository': 'x/y'}, 'roles': {}}).encode()\n"
                "cfg = ts.load_config(raw)\n"
                "assert ts.roles_policy(cfg)['repository'] == 'x/y'\n"
                "pats = ts.sensitive_patterns(['*.tf'])\n"
                "assert ts.is_sensitive('infra/main.tf', pats)\n"
                "assert ts.is_sensitive('pyproject.toml')\n"
                "assert len(ts.sha(b'abc')) == 64\n"
                "ts.orca_executable = lambda root=None: 'orca'\n"
                "ts.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(['orca'], 2, stdout='oops', stderr='err')\n"
                "try:\n"
                "    ts.orca('check')\n"
                "except ValueError as exc:\n"
                "    assert 'rc=2' in str(exc) and 'err' in str(exc) and 'oops' in str(exc)\n"
                "else:\n"
                "    raise AssertionError('expected non-JSON error')\n"
                "print('STANDALONE_POLICY_OK')\n"
            )
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-c", probe, str(bundle / "task_scope.py")],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("STANDALONE_POLICY_OK", result.stdout)


class OrcaClientTests(unittest.TestCase):
    def test_run_orca_parses_json_and_builds_flags(self):
        completed = subprocess.CompletedProcess(
            ["orca"], 0, stdout='{"ok": true, "result": {"ready": true}}', stderr=""
        )
        with (
            patch.object(orca_client.executables, "orca_executable", return_value="/opt/bin/orca") as resolve,
            patch.object(orca_client.subprocess, "run", return_value=completed) as run,
        ):
            code, payload = orca_client.run_orca(["terminal", "show", "--terminal", "term_worker"])
        self.assertEqual(code, 0)
        self.assertEqual(payload, {"ok": True, "result": {"ready": True}})
        resolve.assert_called_once_with(None)
        self.assertEqual(
            run.call_args.args[0],
            ["/opt/bin/orca", "terminal", "show", "--terminal", "term_worker", "--json"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 60.0)

        nonzero = subprocess.CompletedProcess(
            ["orca"], 1, stdout='{"ok": false, "error": {"code": "timeout"}}', stderr=""
        )
        with (
            patch.object(orca_client.executables, "orca_executable", return_value="/opt/bin/orca") as resolve,
            patch.object(orca_client.subprocess, "run", return_value=nonzero) as run,
        ):
            code, payload = orca_client.run_orca(
                ("terminal", "wait"), root=Path("/example"), timeout=15, local_only=True
            )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        resolve.assert_called_once_with(Path("/example"))
        self.assertEqual(
            run.call_args.args[0],
            ["/opt/bin/orca", "terminal", "wait", "--environment", "local", "--json"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

        with self.assertRaises(TypeError):
            orca_client.run_orca("status")  # type: ignore[arg-type]

    def test_run_orca_rejects_non_json_and_non_dict_with_bounded_diagnostics(self):
        bad = subprocess.CompletedProcess(
            ["orca"], 3, stdout="bad stdout", stderr="daemon unavailable"
        )
        with patch.object(orca_client.subprocess, "run", return_value=bad):
            with self.assertRaises(ValueError) as ctx:
                orca_client.run_orca(["status"], cli="/opt/bin/orca")
        msg = str(ctx.exception)
        self.assertIn("rc=3", msg)
        self.assertIn("daemon unavailable", msg)
        self.assertIn("bad stdout", msg)

        empty = subprocess.CompletedProcess(["orca"], 9, stdout="  ", stderr="")
        with patch.object(orca_client.subprocess, "run", return_value=empty):
            with self.assertRaises(ValueError) as ctx:
                orca_client.run_orca(["status"], cli="/opt/bin/orca")
        self.assertIn("(rc=9)", str(ctx.exception))
        self.assertNotIn("stderr=", str(ctx.exception))
        self.assertNotIn("stdout=", str(ctx.exception))

        huge = subprocess.CompletedProcess(["orca"], 1, stdout="S" * 500, stderr="E" * 500)
        with patch.object(orca_client.subprocess, "run", return_value=huge):
            with self.assertRaises(ValueError) as ctx:
                orca_client.run_orca(["status"], cli="/opt/bin/orca")
        msg = str(ctx.exception)
        self.assertIn("E" * 300, msg)
        self.assertNotIn("E" * 301, msg)
        self.assertIn("S" * 300, msg)
        self.assertNotIn("S" * 301, msg)

        for non_dict in ("[]", "null", '"text"', "42"):
            completed = subprocess.CompletedProcess(["orca"], 0, stdout=non_dict, stderr="")
            with (
                self.subTest(non_dict=non_dict),
                patch.object(orca_client.subprocess, "run", return_value=completed),
            ):
                with self.assertRaisesRegex(ValueError, "invalid receipt shape"):
                    orca_client.run_orca(["status"], cli="/opt/bin/orca")

    def test_orca_json_returns_result_dict_and_rejects_failures(self):
        ok = subprocess.CompletedProcess(
            ["orca"], 0, stdout='{"ok": true, "result": {"dispatchId": "ctx_fixture"}}', stderr=""
        )
        with patch.object(orca_client.subprocess, "run", return_value=ok):
            result = orca_client.orca_json(["orchestration", "check"], cli="/opt/bin/orca")
        self.assertEqual(result, {"dispatchId": "ctx_fixture"})

        err_with_field = subprocess.CompletedProcess(
            ["orca"], 1, stdout='{"ok": false, "error": "permission denied"}', stderr="ignored"
        )
        with patch.object(orca_client.subprocess, "run", return_value=err_with_field):
            with self.assertRaisesRegex(ValueError, "permission denied"):
                orca_client.orca_json(["orchestration", "check"], cli="/opt/bin/orca")

        err_stderr_fallback = subprocess.CompletedProcess(
            ["orca"], 1, stdout='{"ok": false}', stderr="F" * 400
        )
        with patch.object(orca_client.subprocess, "run", return_value=err_stderr_fallback):
            with self.assertRaises(ValueError) as ctx:
                orca_client.orca_json(["orchestration", "check"], cli="/opt/bin/orca")
        self.assertIn("F" * 300, str(ctx.exception))
        self.assertNotIn("F" * 301, str(ctx.exception))

        for bad_result in (
            '{"ok": true, "result": [1, 2]}',
            '{"ok": true, "result": null}',
            '{"ok": true}',
        ):
            completed = subprocess.CompletedProcess(["orca"], 0, stdout=bad_result, stderr="")
            with (
                self.subTest(bad_result=bad_result),
                patch.object(orca_client.subprocess, "run", return_value=completed),
            ):
                with self.assertRaisesRegex(ValueError, "invalid result shape"):
                    orca_client.orca_json(["orchestration", "check"], cli="/opt/bin/orca")


if __name__ == "__main__":
    unittest.main()
