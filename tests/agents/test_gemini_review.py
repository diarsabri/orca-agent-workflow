"""Cross-platform tests for the Gemini CLI reviewer adapter, review CLI, and review-gate."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# The runtime under test: the kit's src/, or a vendored or installed copy.
sys.path.insert(
    0,
    os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME")
    or str(Path(__file__).resolve().parents[2] / "src"),
)
from orca_agent_workflow import (  # noqa: E402
    __version__,
    cli,
    gemini_review,
    providers,
    review,
    review_gate,
)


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


def _verdict_markdown(payload: dict[str, object], intro: str = "# Review Report\n") -> str:
    return (
        f"{intro}\n"
        "```json review-verdict\n"
        f"{json.dumps(payload, indent=2)}\n"
        "```\n"
    )


def _fake_cli_runner_patch(binary: Path):
    """Ensure a Python fake CLI script runs via a real child subprocess on all OSes (incl. Windows)."""
    if os.name != "nt" and os.access(binary, os.X_OK):
        return contextlib.nullcontext()
    real_run = subprocess.run
    real_popen = subprocess.Popen
    bin_str = str(binary)

    def run_with_python(argv, *args, **kwargs):
        if argv and str(argv[0]) == bin_str:
            argv = [sys.executable, bin_str, *argv[1:]]
        return real_run(argv, *args, **kwargs)

    def popen_with_python(argv, *args, **kwargs):
        if argv and str(argv[0]) == bin_str:
            argv = [sys.executable, bin_str, *argv[1:]]
        return real_popen(argv, *args, **kwargs)

    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(gemini_review.subprocess, "run", side_effect=run_with_python))
    stack.enter_context(
        patch.object(gemini_review.subprocess, "Popen", side_effect=popen_with_python)
    )
    return stack


GOOD_FAKE_GEMINI_CLI = r"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
settings_path = Path(os.environ["GEMINI_CLI_SYSTEM_SETTINGS_PATH"])
cfg_home = Path(os.environ["GEMINI_CLI_HOME"])
assert settings_path.is_file(), "missing GEMINI_CLI_SYSTEM_SETTINGS_PATH"
assert (cfg_home / ".gemini" / "settings.json").is_file(), "missing GEMINI_CLI_HOME settings.json"
settings = json.loads(settings_path.read_text(encoding="utf-8"))
assert settings["tools"]["core"] == [], settings
assert "run_shell_command" in settings["tools"]["exclude"], settings
assert "write_file" in settings["tools"]["exclude"], settings

if "--version" in args:
    print("gemini-cli 0.9.1-test")
    sys.exit(0)

if "--help" in args:
    print("Usage: gemini [options]")
    print("  -m, --model <model>            Model ID")
    print("  -p, --prompt <text>            Non-interactive prompt")
    print("  --output-format <text|json>    Output format")
    sys.exit(0)

model = args[args.index("--model") + 1]
out_fmt = args[args.index("--output-format") + 1]
assert out_fmt == "json", out_fmt
prompt = sys.stdin.read()
assert "Every readable path is copied" in prompt, prompt

cwd = Path.cwd()
assert (cwd / "src.txt").read_text(encoding="utf-8") == "hello\n"
if (cwd / "sub/helper.txt").exists():
    assert (cwd / "sub/helper.txt").read_text(encoding="utf-8") == "helper-body\n"
if (cwd / ".tmp/agent-reviews/evidence.txt").exists():
    assert (
        (cwd / ".tmp/agent-reviews/evidence.txt").read_text(encoding="utf-8")
        == "frozen-evidence\n"
    )

payload = {
    "session_id": "gem-session-ok-001",
    "response": "# Gemini Review Report\n\nNo blocking issues found.\n",
    "stats": {
        "models": {
            model: {
                "api": {"totalRequests": 1, "totalErrors": 0},
                "tokens": {"prompt": 100, "candidates": 40, "total": 140},
            }
        },
        "tools": {"totalCalls": 0, "totalSuccess": 0, "totalFail": 0},
    },
}
print(json.dumps(payload))
"""


class GeminiReviewAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        bin_name = "gemini.exe" if os.name == "nt" else "gemini"
        self.binary = self.base / "host-bin" / bin_name
        self.binary.parent.mkdir(parents=True)
        self.qualification = self.base / "qualification.json"
        self.policy = self.base / "policy.json"
        self.cache_dir = self.base / "cache"
        self.write_policy(enabled=True)
        self._install_fake_cli(GOOD_FAKE_GEMINI_CLI)
        self.patch_bin = patch.object(
            gemini_review, "gemini_binary", return_value=self.binary
        )
        self.patch_bin.start()
        self.addCleanup(self.patch_bin.stop)
        self.patch_cache = patch.object(gemini_review, "CACHE", self.cache_dir)
        self.patch_cache.start()
        self.addCleanup(self.patch_cache.stop)

    def _install_fake_cli(self, source: str) -> None:
        self.binary.write_text(
            f"#!{sys.executable}\n{source.lstrip()}", encoding="utf-8", newline="\n"
        )
        if os.name != "nt":
            self.binary.chmod(0o755)

    def write_policy(self, *, enabled: bool = True, model: str = "gemini-2.5-pro") -> None:
        config = {
            "version": 1,
            "runtime": {"package": "orca-agent-workflow", "version": __version__},
            "project": {"name": "Example", "repository": "example/app"},
            "roles": {
                "reviewer": [{"agent": "gemini", "model": model, "enabled": enabled}]
            },
        }
        self.policy.write_text(json.dumps(config), encoding="utf-8", newline="\n")

    def write_qualification(
        self,
        *,
        passed: bool = True,
        binary_sha256: str | None = None,
        adapter_sha256: str | None = None,
        profile_sha256: str | None = None,
    ) -> None:
        record = {
            "version": 1,
            "agent": "gemini",
            "role": "reviewer",
            "passed": passed,
            "results": {
                "version_ok": passed,
                "help_ok": passed,
                "supports_output_format": passed,
                "supports_prompt_flag": passed,
                "supports_model_flag": passed,
                "readonly_config_isolated": passed,
            },
            "gemini_path": str(self.binary),
            "binary_sha256": binary_sha256 or gemini_review.task_scope.digest(self.binary),
            "gemini_version": "gemini-cli 0.9.1-test",
            "profile_sha256": profile_sha256 or gemini_review.profile_digest(),
            "adapter_sha256": adapter_sha256
            or gemini_review.task_scope.digest(Path(gemini_review.__file__).resolve()),
            "checked_at": time.time(),
        }
        self.qualification.write_text(json.dumps(record), encoding="utf-8", newline="\n")

    def _prepare_reviewer_checkout(
        self,
        extra_files: dict[str, str] | None = None,
        tmp_review_files: dict[str, str] | None = None,
        brief_text: str = "Review the diff.\n",
    ) -> tuple[Path, Path, Path, str]:
        repo = self.base / "repo"
        repo.mkdir()
        tracked: dict[str, str] = {"src.txt": "hello\n"}
        if extra_files:
            tracked.update(extra_files)
        if tmp_review_files:
            tracked[".gitignore"] = ".tmp/\n"
        for rel, content in tracked.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        _git(repo, "init", "-q")
        head = _commit(repo, "init")
        read_paths = [p for p in sorted(tracked) if p != ".gitignore"]
        if tmp_review_files:
            for rel, content in sorted(tmp_review_files.items()):
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
                read_paths.append(rel)
        manifest = self.base / "reviewer-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 3,
                    "root": str(repo.resolve()),
                    "head": head,
                    "role": "reviewer",
                    "approval_reference": "issue-14-test",
                    "expires_at": time.time() + 1800,
                    "read": read_paths,
                    "write": [],
                    "sensitive": [],
                    "commands": {},
                    "runtime_read": [],
                    "infrastructure": [],
                    "policy_base": head,
                    "sensitive_extra": [],
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        brief = self.base / "brief.md"
        brief.write_text(brief_text, encoding="utf-8", newline="\n")
        return repo, manifest, brief, head

    def test_qualify_succeeds_cross_platform_and_cli_writes_out(self):
        qual_out = self.base / "nested/gemini-qual.json"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            _fake_cli_runner_patch(self.binary),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = gemini_review.main(["qualify", "--out", str(qual_out)])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertTrue(qual_out.is_file())
        record = json.loads(qual_out.read_text(encoding="utf-8"))
        self.assertEqual(record, json.loads(stdout.getvalue()))
        self.assertTrue(record["passed"])
        self.assertEqual(record["agent"], "gemini")
        self.assertEqual(record["role"], "reviewer")
        self.assertEqual(record["gemini_version"], "gemini-cli 0.9.1-test")
        self.assertEqual(record["binary_sha256"], gemini_review.task_scope.digest(self.binary))
        self.assertEqual(
            record["adapter_sha256"],
            gemini_review.task_scope.digest(Path(gemini_review.__file__).resolve()),
        )
        self.assertEqual(record["profile_sha256"], gemini_review.profile_digest())
        self.assertTrue(all(record["results"].values()))
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_qualify_fails_closed_when_binary_missing_or_checkout_local_or_batch(self):
        self.patch_bin.stop()
        empty_path = self.base / "empty-path"
        empty_path.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty_path)}):
            with self.assertRaisesRegex(ValueError, "not installed"):
                gemini_review.qualify(self.base)

        # Checkout-local binary is refused.
        checkout = self.base / "checkout"
        checkout.mkdir()
        local_name = "gemini.exe" if os.name == "nt" else "gemini"
        local_bin = checkout / local_name
        local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            local_bin.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(checkout)}):
            with self.assertRaisesRegex(ValueError, "not installed"):
                gemini_review.qualify(checkout)

        # Windows batch shims are refused via providers.resolve_executable.
        batch_dir = self.base / "win-batch"
        batch_dir.mkdir()
        (batch_dir / "gemini.cmd").write_text("@echo off\r\n", encoding="utf-8")
        adapter = providers.get_provider("gemini")
        assert adapter is not None
        with patch.dict(os.environ, {"PATH": str(batch_dir)}):
            with self.assertRaisesRegex(ValueError, "batch launcher"):
                adapter.resolve_executable(checkout, windows=True)

    def test_qualify_fails_closed_on_version_help_or_mutation_probe_failures(self):
        bad_version_cli = "import sys\nprint('error', file=sys.stderr)\nsys.exit(1)\n"
        self._install_fake_cli(bad_version_cli)
        with _fake_cli_runner_patch(self.binary):
            rec = gemini_review.qualify(self.base)
        self.assertFalse(rec["passed"])
        self.assertFalse(rec["results"]["version_ok"])

        missing_flags_cli = (
            "import sys\n"
            "if '--version' in sys.argv: print('gemini 0.1.0'); sys.exit(0)\n"
            "if '--help' in sys.argv: print('Usage: gemini --model <m>'); sys.exit(0)\n"
        )
        self._install_fake_cli(missing_flags_cli)
        with _fake_cli_runner_patch(self.binary):
            rec_flags = gemini_review.qualify(self.base)
        self.assertFalse(rec_flags["passed"])
        self.assertFalse(rec_flags["results"]["supports_output_format"])
        self.assertFalse(rec_flags["results"]["supports_prompt_flag"])
        self.assertTrue(rec_flags["results"]["supports_model_flag"])

        mutating_cli = (
            "import sys\n"
            "from pathlib import Path\n"
            "if '--version' in sys.argv:\n"
            "    (Path.cwd() / 'rogue.txt').write_text('x', encoding='utf-8')\n"
            "    print('gemini 0.1.0')\n"
            "    sys.exit(0)\n"
            "if '--help' in sys.argv:\n"
            "    print('Usage: gemini --model <m> -p <t> --output-format json')\n"
            "    sys.exit(0)\n"
        )
        self._install_fake_cli(mutating_cli)
        qual_out = self.base / "failed-qual.json"
        stdout = io.StringIO()
        with (
            _fake_cli_runner_patch(self.binary),
            contextlib.redirect_stdout(stdout),
        ):
            code = gemini_review.main(["qualify", "--out", str(qual_out)])
        self.assertEqual(code, 1)
        rec_mut = json.loads(qual_out.read_text(encoding="utf-8"))
        self.assertFalse(rec_mut["passed"])
        self.assertFalse(rec_mut["results"]["readonly_config_isolated"])

    def test_run_refuses_failed_stale_or_tampered_qualification_and_bad_model_or_policy(self):
        manifest = self.base / "missing-manifest.json"
        brief = self.base / "missing-brief.md"
        out = self.base / "out-refuse"

        # Non-exact model alias rejected immediately.
        self.write_qualification(passed=True)
        with self.assertRaisesRegex(ValueError, "exact model ID"):
            gemini_review.run(
                manifest, brief, out, self.qualification, "gemini-2.5-pro-latest", policy=self.policy
            )

        # Failed qualification rejected.
        self.write_qualification(passed=False)
        with self.assertRaisesRegex(ValueError, "qualification"):
            gemini_review.run(
                manifest, brief, out, self.qualification, "gemini-2.5-pro", policy=self.policy
            )

        # Stale binary, adapter, or profile digest rejected.
        for field in ("binary_sha256", "adapter_sha256", "profile_sha256"):
            self.write_qualification(passed=True, **{field: "0" * 64})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "qualification"):
                gemini_review.run(
                    manifest, brief, out, self.qualification, "gemini-2.5-pro", policy=self.policy
                )

        # Disabled profile in trusted policy rejected.
        self.write_qualification(passed=True)
        self.write_policy(enabled=False)
        with self.assertRaisesRegex(ValueError, "not enabled"):
            gemini_review.run(
                manifest, brief, out, self.qualification, "gemini-2.5-pro", policy=self.policy
            )
        self.assertFalse(out.exists())

    def test_run_e2e_frozen_input_review_succeeds_and_writes_receipt(self):
        _, manifest, brief, head = self._prepare_reviewer_checkout(
            extra_files={"sub/helper.txt": "helper-body\n"},
            tmp_review_files={".tmp/agent-reviews/evidence.txt": "frozen-evidence\n"},
        )
        with _fake_cli_runner_patch(self.binary):
            qual = gemini_review.qualify(self.base)
        self.assertTrue(qual["passed"])
        self.qualification.write_text(json.dumps(qual), encoding="utf-8", newline="\n")

        out = self.base / "out-e2e-ok"
        with _fake_cli_runner_patch(self.binary):
            receipt = gemini_review.run(
                manifest,
                brief,
                out,
                self.qualification,
                "gemini-2.5-pro",
                policy=self.policy,
                base_sha="b" * 40,
            )

        written = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt, written)
        self.assertEqual(receipt["version"], 1)
        self.assertEqual(receipt["agent"], "gemini")
        self.assertEqual(receipt["role"], "reviewer")
        self.assertEqual(receipt["model"], "gemini-2.5-pro")
        self.assertEqual(receipt["effective_model"], "gemini-2.5-pro")
        self.assertEqual(receipt["session_models"], ["gemini-2.5-pro"])
        self.assertEqual(receipt["model_evidence"], "gemini-session-metadata")
        self.assertEqual(
            receipt["qualification_sha256"],
            gemini_review.task_scope.digest(self.qualification),
        )
        self.assertEqual(receipt["binary_sha256"], qual["binary_sha256"])
        self.assertEqual(receipt["adapter_sha256"], qual["adapter_sha256"])
        self.assertEqual(receipt["head_sha"], head)
        self.assertEqual(receipt["base_sha"], "b" * 40)
        self.assertEqual(receipt["session_id"], "gem-session-ok-001")
        self.assertTrue(receipt["dispatch_id"])
        self.assertEqual(receipt["inputs_changed"], [])
        self.assertEqual(receipt["returncode"], 0)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["status"], "completed")
        self.assertIn("No blocking issues found.", (out / "report.md").read_text(encoding="utf-8"))
        self.assertTrue((out / "session.json").is_file())
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_run_rejects_model_mismatch_and_still_writes_launch_json(self):
        _, manifest, brief, _ = self._prepare_reviewer_checkout()
        mismatch_cli = r"""
import json, sys
sys.stdin.read()
print(json.dumps({
    "session_id": "gem-session-wrong-model",
    "response": "# Review\n\nLooks fine.\n",
    "stats": {"models": {"gemini-2.5-flash": {"api": {"totalRequests": 1}}}},
}))
"""
        self._install_fake_cli(mismatch_cli)
        self.write_qualification(passed=True)
        out = self.base / "out-model-mismatch"

        with _fake_cli_runner_patch(self.binary):
            with self.assertRaisesRegex(ValueError, "did not record exactly the requested model"):
                gemini_review.run(
                    manifest,
                    brief,
                    out,
                    self.qualification,
                    "gemini-2.5-pro",
                    policy=self.policy,
                )

        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["model"], "gemini-2.5-pro")
        self.assertEqual(receipt["effective_model"], "gemini-2.5-flash")
        self.assertEqual(receipt["session_models"], ["gemini-2.5-flash"])
        self.assertEqual(receipt["inputs_changed"], [])

    def test_run_handles_broken_pipe_and_early_exit_writing_launch_json(self):
        # 1. Deterministic unit test for BrokenPipeError on stdin.write / stdin.close.
        _, manifest, brief, _ = self._prepare_reviewer_checkout()
        self.write_qualification(passed=True)
        out_unit = self.base / "out-broken-pipe-unit"

        class BrokenPipeStdin:
            def write(self, _data):
                raise BrokenPipeError("child exited early")

            def close(self):
                raise BrokenPipeError("pipe closed")

        class FakeProcess:
            def __init__(self, argv, **kwargs):
                self.stdin = BrokenPipeStdin()
                kwargs["stderr"].write("fatal: early exit\n")
                kwargs["stderr"].flush()

            def poll(self):
                return 2

            def wait(self, timeout=None):
                return 2

            def terminate(self):
                pass

            def kill(self):
                pass

        real_popen = subprocess.Popen

        def dispatch_popen(argv, *args, **kwargs):
            if argv and str(argv[0]) == str(self.binary):
                return FakeProcess(argv, **kwargs)
            return real_popen(argv, *args, **kwargs)

        with patch.object(gemini_review.subprocess, "Popen", side_effect=dispatch_popen):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                gemini_review.run(
                    manifest, brief, out_unit, self.qualification, "gemini-2.5-pro", policy=self.policy
                )
        receipt = json.loads((out_unit / "launch.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["returncode"], 2)
        self.assertEqual(receipt["inputs_changed"], [])

        # 2. Real subprocess early exit with 256KB prompt triggering OS pipe closure.
        big_brief = self.base / "big-brief.md"
        big_brief.write_text("A" * 262_144 + "\n", encoding="utf-8", newline="\n")
        early_exit_cli = "import sys\nsys.stdin.close()\nprint('fatal', file=sys.stderr)\nsys.exit(3)\n"
        self._install_fake_cli(early_exit_cli)
        self.write_qualification(passed=True)
        out_e2e = self.base / "out-broken-pipe-e2e"

        with _fake_cli_runner_patch(self.binary):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                gemini_review.run(
                    manifest, big_brief, out_e2e, self.qualification, "gemini-2.5-pro", policy=self.policy
                )
        receipt_e2e = json.loads((out_e2e / "launch.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt_e2e["ok"])
        self.assertEqual(receipt_e2e["returncode"], 3)
        self.assertEqual(receipt_e2e["inputs_changed"], [])
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_run_detects_modified_deleted_and_created_frozen_inputs(self):
        _, manifest, brief, _ = self._prepare_reviewer_checkout(extra_files={"keep.txt": "keep\n"})
        tampering_cli = r"""
import json, sys
from pathlib import Path

args = sys.argv[1:]
model = args[args.index("--model") + 1]
sys.stdin.read()
cwd = Path.cwd()
(cwd / "src.txt").write_text("tampered\n", encoding="utf-8")
(cwd / "keep.txt").unlink()
(cwd / "planted.txt").write_text("new\n", encoding="utf-8")
(cwd / "rogue-dir").mkdir()
print(json.dumps({
    "session_id": "gem-session-tamper",
    "response": "# Review\n\nTampered.\n",
    "stats": {"models": {model: {"api": {"totalRequests": 1}}}},
}))
"""
        self._install_fake_cli(tampering_cli)
        self.write_qualification(passed=True)
        out = self.base / "out-tamper"

        with _fake_cli_runner_patch(self.binary):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                gemini_review.run(
                    manifest, brief, out, self.qualification, "gemini-2.5-pro", policy=self.policy
                )

        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["returncode"], 0)
        self.assertEqual(
            receipt["inputs_changed"],
            ["keep.txt", "src.txt", "planted.txt", "rogue-dir"],
        )
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_cli_registration_and_clean_error_formatting(self):
        self.assertIn("gemini-review", cli.COMMANDS)
        self.assertEqual(cli.COMMANDS["gemini-review"][0], "gemini_review")
        self.assertIn("gemini-review", cli.usage())

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = gemini_review.main(
                [
                    "run",
                    "--manifest",
                    str(self.base / "missing.json"),
                    "--brief",
                    str(self.base / "missing.md"),
                    "--out",
                    str(self.base / "out-cli"),
                    "--qualification",
                    str(self.base / "no-qual.json"),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("gemini-review:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class GeminiReviewCliAndGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()

    def _init_configured_repo(self) -> tuple[Path, str, str]:
        root = (self.tmp / "configured-gemini-app").resolve()
        root.mkdir()
        _git(root, "init", "-q")
        base_config = {
            "version": 1,
            "runtime": {"package": "orca-agent-workflow", "version": __version__},
            "project": {"name": "Gemini App", "repository": "acme/gemini-app", "checks": []},
            "max_fix_rounds": 2,
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": {
                "planner": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "gemini", "model": "gemini-2.5-pro", "enabled": True},
                ],
                "implementer": [
                    {"agent": "claude", "model": "claude-sonnet-5-5", "enabled": True},
                ],
                "reviewer": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "gemini", "model": "gemini-2.5-pro", "enabled": True},
                ],
            },
            "sensitive_patterns": [],
        }
        wf_path = root / ".agents/workflow.json"
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text(json.dumps(base_config, indent=2) + "\n", encoding="utf-8", newline="\n")
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
        base = _commit(root, "base commit")

        (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        (root / "Makefile").write_text("test:\n\t@true\n", encoding="utf-8", newline="\n")
        head = _commit(root, "update app and add Makefile")
        return root, base, head

    def _run_review_in(self, root: Path, argv: list[str]) -> tuple[int, str, str]:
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

    def test_review_cli_dry_run_and_full_gemini_run_passing_review_gate(self):
        root, base, head = self._init_configured_repo()

        # 1. Dry-run automatically selects cross-provider Gemini reviewer for Claude planner.
        code, out, err = self._run_review_in(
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
        self.assertEqual(plan["reviewer"], {"agent": "gemini", "model": "gemini-2.5-pro"})
        self.assertTrue(plan["cross_provider"])
        self.assertEqual(plan["model_calls"], 0)
        self.assertIn("gemini-review", plan["command_preview"])

        # 2. Missing --qualification fails closed before invoking gemini_review.run.
        with patch.object(gemini_review, "run") as mocked_run:
            code_no_qual, _, err_no_qual = self._run_review_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "claude:claude-opus-5-5",
                    "--reviewer",
                    "gemini:gemini-2.5-pro",
                ],
            )
        self.assertEqual(code_no_qual, 1)
        self.assertIn("--qualification", err_no_qual)
        mocked_run.assert_not_called()

        # 3. Full end-to-end run using real gemini_review.qualify + real gemini_review.run + fake CLI.
        bin_name = "gemini.exe" if os.name == "nt" else "gemini"
        fake_bin = self.tmp / "host-bin" / bin_name
        fake_bin.parent.mkdir(parents=True)
        pass_report = _verdict_markdown(
            {
                "verdict": "pass",
                "summary": "Reviewed app.py and Makefile cleanly with Gemini.",
                "coverage": {
                    "complete_diff": True,
                    "acceptance_criteria": True,
                    "test_evidence": True,
                },
                "sensitive_files_reviewed": ["Makefile"],
                "findings": [],
            }
        )
        fake_cli_source = f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if "--version" in args:
    print("gemini-cli 0.9.1-test")
    sys.exit(0)
if "--help" in args:
    print("Usage: gemini --model <m> -p <t> --output-format json")
    sys.exit(0)
model = args[args.index("--model") + 1]
sys.stdin.read()
print(json.dumps({{
    "session_id": "gem-e2e-session-42",
    "response": {pass_report!r},
    "stats": {{"models": {{model: {{"api": {{"totalRequests": 1}}}}}}}},
}}))
"""
        fake_bin.write_text(fake_cli_source, encoding="utf-8", newline="\n")
        if os.name != "nt":
            fake_bin.chmod(0o755)

        qual_file = self.tmp / "gemini-qual.json"
        cache_dir = self.tmp / "gemini-cache"
        out_dir = self.tmp / "gemini-review-out"

        with (
            patch.object(gemini_review, "gemini_binary", return_value=fake_bin),
            patch.object(gemini_review, "CACHE", cache_dir),
            _fake_cli_runner_patch(fake_bin),
        ):
            qual_record = gemini_review.qualify(root)
            self.assertTrue(qual_record["passed"])
            qual_file.write_text(json.dumps(qual_record), encoding="utf-8", newline="\n")

            code_run, out_run, err_run = self._run_review_in(
                root,
                [
                    "--base",
                    base,
                    "--planner",
                    "claude:claude-opus-5-5",
                    "--reviewer",
                    "gemini:gemini-2.5-pro",
                    "--qualification",
                    str(qual_file),
                    "--out",
                    str(out_dir),
                    "--json",
                ],
            )

        self.assertEqual(code_run, 0, err_run)
        result = json.loads(out_run)
        self.assertTrue(result["ok"])
        self.assertTrue(result["gate_passed"])
        self.assertEqual(result["gate_errors"], [])
        self.assertEqual(result["reviewer"], {"agent": "gemini", "model": "gemini-2.5-pro"})

        record = json.loads((out_dir / "review.json").read_text(encoding="utf-8"))
        self.assertEqual(record["reviewer"]["model_evidence"], "gemini-session-metadata")
        self.assertEqual(
            record["reviewer"]["qualification_sha256"],
            review_gate.digest(qual_file),
        )
        self.assertEqual(record["reviewer"]["session_id"], "gem-e2e-session-42")

        # Validate the produced evidence independently via review_gate.main().
        old_cwd = Path.cwd()
        old_argv = sys.argv[:]
        gate_out = io.StringIO()
        gate_err = io.StringIO()
        os.chdir(root)
        try:
            sys.argv = [
                "review-gate",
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

    def test_review_gate_validates_gemini_records_and_receipts_strictly(self):
        policy = {
            "version": 2,
            "repository": "example/project",
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": {
                "planner": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                ],
                "reviewer": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "gemini", "model": "gemini-2.5-pro", "enabled": True},
                ],
            },
        }
        head = "a" * 40
        base = "b" * 40
        qual_sha = "f" * 64
        record = {
            "version": 1,
            "repository": "example/project",
            "head_sha": head,
            "base_sha": base,
            "policy_sha256": "c" * 64,
            "planner": {"agent": "claude", "model": "claude-opus-5-5"},
            "verdict": "pass",
            "implementation_authorship": "agent",
            "implementer_session_id": "impl-1",
            "reviewer": {
                "agent": "gemini",
                "requested_model": "gemini-2.5-pro",
                "effective_model": "gemini-2.5-pro",
                "session_id": "gem-sess-1",
                "dispatch_id": "dispatch-gem-1",
                "fresh_session": True,
                "model_evidence": "gemini-session-metadata",
                "qualification_sha256": qual_sha,
            },
            "coverage": {
                "complete_diff": True,
                "acceptance_criteria": True,
                "test_evidence": True,
            },
            "findings": [],
            "sensitive_files_reviewed": [],
            "summary": "All clean.",
            "launch_receipt_sha256": "d" * 64,
            "review_report_sha256": "e" * 64,
        }
        receipt = {
            "version": 1,
            "agent": "gemini",
            "role": "reviewer",
            "model": "gemini-2.5-pro",
            "effective_model": "gemini-2.5-pro",
            "session_models": ["gemini-2.5-pro"],
            "model_evidence": "gemini-session-metadata",
            "qualification_sha256": qual_sha,
            "binary_sha256": "1" * 64,
            "adapter_sha256": "2" * 64,
            "head_sha": head,
            "base_sha": base,
            "session_id": "gem-sess-1",
            "dispatch_id": "dispatch-gem-1",
            "inputs_changed": [],
            "returncode": 0,
            "ok": True,
            "status": "completed",
        }

        # Valid pass.
        self.assertEqual(
            review_gate.validate_review(record, policy, head=head, base=base, policy_digest="c" * 64),
            [],
        )
        self.assertEqual(
            review_gate.gemini_receipt_errors(receipt, record, head=head, base=base),
            [],
        )

        # Missing / wrong model_evidence fails validate_review.
        bad_ev = copy.deepcopy(record)
        bad_ev["reviewer"]["model_evidence"] = "client-reported"
        self.assertIn(
            "Gemini reviewer needs gemini-session-metadata model evidence",
            review_gate.validate_review(bad_ev, policy, head=head, base=base, policy_digest="c" * 64),
        )

        # Missing / short qualification_sha256 fails validate_review.
        for bad_q in (None, "", "not-a-sha", "g" * 64):
            bad_rec = copy.deepcopy(record)
            bad_rec["reviewer"]["qualification_sha256"] = bad_q
            with self.subTest(qualification_sha256=bad_q):
                self.assertIn(
                    "Gemini reviewer needs the qualification digest",
                    review_gate.validate_review(
                        bad_rec, policy, head=head, base=base, policy_digest="c" * 64
                    ),
                )

        # Receipt mutations must each produce an explicit error.
        mutations = [
            ("agent", "codex", "agent mismatch"),
            ("role", "implementer", "role must be reviewer"),
            ("ok", False, "ok is not true"),
            ("returncode", 1, "non-zero returncode"),
            ("returncode", False, "non-zero returncode"),
            ("inputs_changed", ["src.py"], "modified review inputs"),
            ("model", "gemini-2.5-flash", "model mismatch"),
            ("effective_model", "gemini-2.5-flash", "effective_model mismatch"),
            ("session_models", ["gemini-2.5-flash"], "session_models mismatch"),
            ("qualification_sha256", "0" * 64, "qualification_sha256 mismatch"),
            ("head_sha", "0" * 40, "head_sha mismatch"),
            ("base_sha", "0" * 40, "base_sha mismatch"),
            ("session_id", "", "session_id mismatch"),
            ("session_id", "other-sess", "session_id mismatch"),
            ("dispatch_id", "other-dispatch", "dispatch_id mismatch"),
            ("status", "failed", "failed or incomplete status"),
        ]
        for field, value, expected_substr in mutations:
            mutated = copy.deepcopy(receipt)
            mutated[field] = value
            with self.subTest(field=field, value=value):
                errs = review_gate.gemini_receipt_errors(mutated, record, head=head, base=base)
                self.assertTrue(
                    any(expected_substr in e for e in errs),
                    f"expected {expected_substr!r} in {errs!r}",
                )

        # Non-dict / empty receipt rejected.
        self.assertTrue(review_gate.gemini_receipt_errors([], record, head=head, base=base))
        self.assertTrue(review_gate.gemini_receipt_errors({}, record, head=head, base=base))

        # CLI review-gate catches tampered Gemini receipt JSON as well.
        ev_dir = self.tmp / "gate-cli-test"
        ev_dir.mkdir()
        wf_cfg = {
            "version": 1,
            "runtime": {"package": "orca-agent-workflow", "version": __version__},
            "project": {"name": "Example", "repository": "example/project"},
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": policy["roles"],
        }
        pol_path = ev_dir / "policy.json"
        pol_path.write_text(json.dumps(wf_cfg), encoding="utf-8", newline="\n")
        rep_path = ev_dir / "report.md"
        rep_path.write_text("Clean review.", encoding="utf-8", newline="\n")
        sens_path = ev_dir / "sensitive.txt"
        sens_path.write_text("", encoding="utf-8", newline="\n")
        rec_path = ev_dir / "review.json"
        rcpt_path = ev_dir / "launch.json"

        bad_receipt = copy.deepcopy(receipt)
        bad_receipt["inputs_changed"] = ["tampered.py"]
        rcpt_path.write_text(json.dumps(bad_receipt), encoding="utf-8", newline="\n")

        cli_record = copy.deepcopy(record)
        cli_record["policy_sha256"] = review_gate.digest(pol_path)
        cli_record["launch_receipt_sha256"] = review_gate.digest(rcpt_path)
        cli_record["review_report_sha256"] = review_gate.digest(rep_path)
        rec_path.write_text(json.dumps(cli_record), encoding="utf-8", newline="\n")

        old_cwd = Path.cwd()
        old_argv = sys.argv[:]
        gate_err = io.StringIO()
        os.chdir(ev_dir)
        try:
            sys.argv = [
                "review-gate",
                "--policy",
                str(pol_path),
                "--record",
                str(rec_path),
                "--head",
                head,
                "--base",
                base,
                "--launch-receipt",
                str(rcpt_path),
                "--review-report",
                str(rep_path),
                "--sensitive-paths",
                str(sens_path),
            ]
            with contextlib.redirect_stderr(gate_err):
                gate_code = review_gate.main()
        finally:
            sys.argv = old_argv
            os.chdir(old_cwd)
        self.assertEqual(gate_code, 1)
        self.assertIn("modified review inputs", gate_err.getvalue())

    def test_standalone_zero_config_review_with_gemini_passes_review_gate(self):
        root = (self.tmp / "plain-gemini-repo").resolve()
        root.mkdir()
        _git(root, "init", "-q")
        (root / "app.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        base = _commit(root, "base")
        (root / "app.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
        head = _commit(root, "head")

        bin_name = "gemini.exe" if os.name == "nt" else "gemini"
        fake_bin = self.tmp / "standalone-bin" / bin_name
        fake_bin.parent.mkdir(parents=True)
        pass_report = _verdict_markdown(
            {
                "verdict": "pass",
                "summary": "Standalone Gemini review passed.",
                "coverage": {
                    "complete_diff": True,
                    "acceptance_criteria": True,
                    "test_evidence": True,
                },
                "sensitive_files_reviewed": [],
                "findings": [],
            }
        )
        fake_bin.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if '--version' in args:\n"
            "    print('gemini-cli 0.9.1-test')\n"
            "    sys.exit(0)\n"
            "if '--help' in args:\n"
            "    print('Usage: gemini --model <m> -p <t> --output-format json')\n"
            "    sys.exit(0)\n"
            "model = args[args.index('--model') + 1]\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'session_id': 'gem-standalone-1', 'response': {pass_report!r}, "
            "'stats': {'models': {model: {'api': {'totalRequests': 1}}}}}))\n",
            encoding="utf-8",
            newline="\n",
        )
        if os.name != "nt":
            fake_bin.chmod(0o755)

        qual_file = self.tmp / "standalone-qual.json"
        cache_dir = self.tmp / "standalone-cache"
        out_dir = self.tmp / "standalone-out"

        with (
            patch.object(gemini_review, "gemini_binary", return_value=fake_bin),
            patch.object(gemini_review, "CACHE", cache_dir),
            _fake_cli_runner_patch(fake_bin),
        ):
            qual_rec = gemini_review.qualify(root)
            self.assertTrue(qual_rec["passed"])
            qual_file.write_text(json.dumps(qual_rec), encoding="utf-8", newline="\n")

            code, out, err = self._run_review_in(
                root,
                [
                    "--base",
                    base,
                    "--reviewer",
                    "gemini:gemini-2.5-pro",
                    "--qualification",
                    str(qual_file),
                    "--out",
                    str(out_dir),
                    "--json",
                ],
            )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["standalone_mode"])
        self.assertTrue(payload["gate_passed"])
        self.assertEqual(payload["head_sha"], head)
        self.assertEqual(payload["reviewer"], {"agent": "gemini", "model": "gemini-2.5-pro"})


if __name__ == "__main__":
    unittest.main()
