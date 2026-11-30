"""Sandboxed native worker runner, environment scrubbing, policy audit, and template parity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))
from orca_agent_workflow import sandbox_worker  # noqa: E402

INTENT_SPEC = """---
title: Add pure retry helper
status: approved
---
# Add pure retry helper

## Goal
Implement a pure retry helper without external dependencies.

## Invariants
- Never swallow KeyboardInterrupt or SystemExit.
- Keep public function signatures backward-compatible.

## Acceptance criteria
- Retries transient errors up to the configured cap.
- Unit tests verify deterministic backoff values.

## Out of scope
- Network client refactoring
"""

SENSITIVE_SPEC = """---
title: Update packaging metadata
status: approved
---
# Update packaging metadata

## Goal
Update project metadata in pyproject.toml.

## Invariants
- Preserve Python 3.11+ support.

## Sensitive files
- `pyproject.toml`: approved metadata update for this task.

## Acceptance criteria
- Packaging metadata parses cleanly.
"""


class SandboxWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        files = {
            "AGENTS.md": "# Contract\n",
            "CLAUDE.md": "@AGENTS.md\n",
            ".gitignore": ".tmp/\n",
            ".claude/settings.json": "{}\n",
            ".agents/workflow.json": json.dumps(
                {
                    "version": 1,
                    "runtime": {"package": "orca-agent-workflow", "version": "0.2.1"},
                    "project": {"name": "Example", "repository": "example/app"},
                    "roles": {},
                    "sensitive_patterns": ["docs/secret-*.md"],
                }
            ),
            "pyproject.toml": "[project]\nname = 'example'\n",
            "src/app.py": "def run():\n    return 'ok'\n",
            "docs/secret-note.md": "classified\n",
            "specs/retry.md": INTENT_SPEC,
            "specs/packaging.md": SENSITIVE_SPEC,
        }
        for rel, content in files.items():
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True)

    def test_environment_credential_scrubbing_and_keep_env(self):
        ambient = {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "HOME": "/home/example",
            "USER": "example",
            "TERM": "xterm-256color",
            "AWS_ACCESS_KEY_ID": "test-aws-id",
            "AWS_SECRET_ACCESS_KEY": "test-aws-secret",
            "AWS_SESSION_TOKEN": "test-aws-session",
            "GITHUB_TOKEN": "test-github-token",
            "GH_TOKEN": "test-gh-token",
            "DATABASE_URL": "postgres://localhost/example",
            "SUPABASE_SERVICE_ROLE_KEY": "test-supabase-key",
            "STRIPE_SECRET_KEY": "test-stripe-key",
            "FLY_API_TOKEN": "test-fly-token",
            "OPENAI_API_KEY": "test-openai-key",
            "ANTHROPIC_API_KEY": "test-anthropic-key",
            "CUSTOM_APP_SECRET": "test-custom-secret",
            "CUSTOM_KEEP_FLAG": "keep-me",
            "EXTRA_TOOL_OPT": "enabled",
        }
        clean, scrubbed = sandbox_worker.scrub_environment(ambient)
        self.assertEqual(clean["PATH"], ambient["PATH"])
        self.assertEqual(clean["HOME"], "/home/example")
        self.assertEqual(clean["TERM"], "xterm-256color")
        for forbidden in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "DATABASE_URL",
            "SUPABASE_SERVICE_ROLE_KEY",
            "STRIPE_SECRET_KEY",
            "FLY_API_TOKEN",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "CUSTOM_APP_SECRET",
            "CUSTOM_KEEP_FLAG",
        ):
            self.assertNotIn(forbidden, clean)
            self.assertIn(forbidden, scrubbed)

        # Explicit --keep-env allowlists specific variables (repeatable + comma-separated).
        kept_clean, kept_scrubbed = sandbox_worker.scrub_environment(
            ambient, keep_env=["CUSTOM_KEEP_FLAG", "DATABASE_URL,EXTRA_TOOL_OPT"]
        )
        self.assertEqual(kept_clean["CUSTOM_KEEP_FLAG"], "keep-me")
        self.assertEqual(kept_clean["DATABASE_URL"], "postgres://localhost/example")
        self.assertEqual(kept_clean["EXTRA_TOOL_OPT"], "enabled")
        self.assertNotIn("DATABASE_URL", kept_scrubbed)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", kept_clean)
        self.assertIn("AWS_SECRET_ACCESS_KEY", kept_scrubbed)

        with self.assertRaisesRegex(ValueError, "Invalid environment variable name"):
            sandbox_worker.scrub_environment(ambient, keep_env=["BAD=NAME"])

    def test_provider_and_exact_model_validation(self):
        sandbox_worker.validate_agent_and_model("claude", "claude-sonnet-4-5")
        sandbox_worker.validate_agent_and_model("codex", "gpt-5.4-codex")
        for bad_agent, bad_model in (
            ("claude", "sonnet"),
            ("claude", "latest"),
            ("codex", "gpt"),
            ("codex", "gpt-5-latest"),
            ("gemini", "gemini-2.5-pro"),
            ("unknown", "gpt-5.4"),
        ):
            with self.subTest(agent=bad_agent, model=bad_model):
                with self.assertRaises(ValueError):
                    sandbox_worker.validate_agent_and_model(bad_agent, bad_model)

    def test_dry_run_json_previews_codex_claude_and_docker_with_zero_model_calls(self):
        ambient = {
            **os.environ,
            "AWS_SECRET_ACCESS_KEY": "redacted",
            "GITHUB_TOKEN": "redacted",
            "OPENAI_API_KEY": "redacted",
            "MY_FEATURE_FLAG": "on",
        }
        # 1. Codex worktree-sandbox dry-run via CLI subprocess (--dry-run --json).
        cli_env = {**ambient, "PYTHONPATH": str(SOURCE)}
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow.sandbox_worker",
                "--spec",
                "specs/retry.md",
                "--agent",
                "codex",
                "--model",
                "gpt-5.4-codex",
                "--keep-env",
                "MY_FEATURE_FLAG",
                "--dry-run",
                "--json",
            ],
            cwd=self.root,
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        plan = json.loads(proc.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["confinement"], "worktree-sandbox")
        self.assertEqual(plan["agent"], "codex")
        self.assertEqual(plan["model"], "gpt-5.4-codex")
        self.assertEqual(plan["base_sha"], self.base)
        self.assertTrue(plan["baseline_clean"])
        self.assertIn("--sandbox", plan["argv"])
        self.assertIn("workspace-write", plan["argv"])
        self.assertIn("AWS_SECRET_ACCESS_KEY", plan["scrubbed_env_keys"])
        self.assertIn("GITHUB_TOKEN", plan["scrubbed_env_keys"])
        self.assertIn("OPENAI_API_KEY", plan["scrubbed_env_keys"])
        self.assertIn("MY_FEATURE_FLAG", plan["kept_env_keys"])
        self.assertEqual(
            plan["intent"]["invariants"],
            [
                "Never swallow KeyboardInterrupt or SystemExit.",
                "Keep public function signatures backward-compatible.",
            ],
        )
        self.assertIn("write_worker_receipt_json", plan["post_run_checks"])

        # 2. Claude worktree-sandbox dry-run.
        claude_plan = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="claude",
            model="claude-sonnet-4-5",
            dry_run=True,
            source_env=ambient,
        )
        self.assertIn("--permission-mode", claude_plan["argv"])
        self.assertIn("acceptEdits", claude_plan["argv"])
        self.assertNotIn("--dangerously-skip-permissions", claude_plan["argv"])

        # 3. Docker-sandbox dry-run preview.
        docker_plan = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="codex",
            model="gpt-5.4-codex",
            confinement="docker-sandbox",
            keep_env=["MY_FEATURE_FLAG"],
            dry_run=True,
            source_env=ambient,
        )
        self.assertEqual(docker_plan["confinement"], "docker-sandbox")
        self.assertIn("--network=none", docker_plan["argv"])
        self.assertIn("--cap-drop=ALL", docker_plan["argv"])
        self.assertIn("MY_FEATURE_FLAG", docker_plan["argv"])
        self.assertIn("workspace-write", docker_plan["argv"])

    def test_fake_cli_execution_scrubs_child_env_and_writes_worker_receipt(self):
        # Run a real Python child process via sys.executable (works natively on POSIX & Windows)
        # to prove credentials are stripped from the actual child environment.
        out_dir = self.root / ".tmp/worker-ok"
        probe_script = (
            "import json, os, pathlib, sys; "
            "prompt = sys.stdin.read(); "
            "assert 'Never swallow KeyboardInterrupt' in prompt; "
            "assert 'AWS_SECRET_ACCESS_KEY' not in os.environ; "
            "assert 'GITHUB_TOKEN' not in os.environ; "
            "assert 'DATABASE_URL' not in os.environ; "
            "assert os.environ.get('KEEP_ME') == 'visible'; "
            "p = pathlib.Path('src/retry.py'); "
            "p.write_text('def retry():\\n    return True\\n', encoding='utf-8'); "
            "print('implemented retry helper')"
        )

        def real_python_runner(argv, **kwargs):
            # Replace the CLI argv with sys.executable -c <probe_script> while forwarding
            # the exact scrubbed env, cwd, and stdin prompt produced by sandbox_worker.
            return subprocess.run([sys.executable, "-c", probe_script], **kwargs)

        ambient = {
            **os.environ,
            "AWS_SECRET_ACCESS_KEY": "must-be-stripped",
            "GITHUB_TOKEN": "must-be-stripped",
            "DATABASE_URL": "postgres://localhost/must-be-stripped",
            "ANTHROPIC_API_KEY": "must-be-stripped",
            "KEEP_ME": "visible",
        }
        receipt = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="claude",
            model="claude-sonnet-4-5",
            out=out_dir,
            keep_env=["KEEP_ME"],
            source_env=ambient,
            binary="/fake/claude",
            runner=real_python_runner,
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["confinement"], "worktree-sandbox")
        self.assertEqual(receipt["agent"], "claude")
        self.assertEqual(receipt["model"], "claude-sonnet-4-5")
        self.assertEqual(receipt["base_sha"], self.base)
        self.assertEqual(receipt["head_sha"], self.base)
        self.assertEqual(receipt["changed_paths"], ["src/retry.py"])
        self.assertEqual(receipt["sensitive_paths"], [])
        self.assertFalse(receipt["protected_control_touched"])
        self.assertEqual(receipt["returncode"], 0)
        for key in ("AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "DATABASE_URL", "ANTHROPIC_API_KEY"):
            self.assertIn(key, receipt["scrubbed_env_keys"])
        self.assertIn("KEEP_ME", receipt["kept_env_keys"])

        saved = json.loads((out_dir / "worker-receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, receipt)
        self.assertIn("implemented retry helper", (out_dir / "stdout.log").read_text(encoding="utf-8"))
        self.assertIn("src/retry.py", (out_dir / "diff.stat").read_text(encoding="utf-8"))

    def test_detects_protected_workflow_control_modifications(self):
        for target_rel in (
            ".agents/workflow.json",
            ".claude/settings.json",
            "AGENTS.md",
            "CLAUDE.md",
        ):
            with self.subTest(protected=target_rel):
                # Restore clean baseline for each subtest.
                self.git("checkout", "--", ".")
                out_dir = self.root / ".tmp" / f"protected-{target_rel.replace('/', '_')}"

                def tamper_runner(argv, **kwargs):
                    target = self.root / target_rel
                    target.write_text(target.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
                    return subprocess.CompletedProcess(argv, 0, stdout="done\n", stderr="")

                receipt = sandbox_worker.run_sandbox_worker(
                    self.root,
                    spec="specs/retry.md",
                    agent="codex",
                    model="gpt-5.4-codex",
                    out=out_dir,
                    source_env={"PATH": os.environ.get("PATH", "/usr/bin")},
                    binary="/fake/codex",
                    runner=tamper_runner,
                )
                self.assertTrue(receipt["protected_control_touched"])
                self.assertIn(target_rel, receipt["protected_control_paths"])
                self.assertIn(target_rel, receipt["changed_paths"])
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["returncode"], 0)
                self.assertTrue((out_dir / "worker-receipt.json").is_file())

    def test_detects_sensitive_files_unapproved_vs_spec_approved(self):
        # 1. Unapproved sensitive modification (default sensitive.json + project sensitive_patterns).
        out_unapproved = self.root / ".tmp/sensitive-unapproved"

        def touch_sensitive(argv, **kwargs):
            (self.root / "pyproject.toml").write_text("[project]\nname = 'changed'\n", encoding="utf-8")
            (self.root / "docs/secret-note.md").write_text("edited\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        receipt = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="codex",
            model="gpt-5.4-codex",
            out=out_unapproved,
            source_env={"PATH": os.environ.get("PATH", "/usr/bin")},
            binary="/fake/codex",
            runner=touch_sensitive,
        )
        self.assertEqual(receipt["sensitive_paths"], ["docs/secret-note.md", "pyproject.toml"])
        self.assertEqual(
            receipt["unapproved_sensitive_paths"], ["docs/secret-note.md", "pyproject.toml"]
        )
        self.assertFalse(receipt["protected_control_touched"])
        self.assertFalse(receipt["ok"])

        # Restore clean baseline and test spec-approved sensitive file.
        self.git("checkout", "--", ".")
        out_approved = self.root / ".tmp/sensitive-approved"

        def touch_approved_only(argv, **kwargs):
            (self.root / "pyproject.toml").write_text("[project]\nname = 'approved'\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        approved_receipt = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/packaging.md",
            agent="claude",
            model="claude-sonnet-4-5",
            out=out_approved,
            source_env={"PATH": os.environ.get("PATH", "/usr/bin")},
            binary="/fake/claude",
            runner=touch_approved_only,
        )
        self.assertEqual(approved_receipt["sensitive_paths"], ["pyproject.toml"])
        self.assertEqual(approved_receipt["unapproved_sensitive_paths"], [])
        self.assertTrue(approved_receipt["ok"])

    def test_dirty_baseline_is_refused_before_launch(self):
        called = False

        def should_not_run(argv, **kwargs):
            nonlocal called
            called = True
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        # 1. Unstaged tracked modification.
        (self.root / "src/app.py").write_text("def run():\n    return 'dirty'\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "dirty checkout"):
            sandbox_worker.run_sandbox_worker(
                self.root,
                spec="specs/retry.md",
                agent="claude",
                model="claude-sonnet-4-5",
                binary="/fake/claude",
                runner=should_not_run,
            )
        self.assertFalse(called)

        # 2. Clean tracked files, but an untracked non-ignored file exists.
        self.git("checkout", "--", ".")
        (self.root / "src/stray.py").write_text("x = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "dirty checkout"):
            sandbox_worker.run_sandbox_worker(
                self.root,
                spec="specs/retry.md",
                agent="codex",
                model="gpt-5.4-codex",
                binary="/fake/codex",
                runner=should_not_run,
            )
        self.assertFalse(called)

    def test_worker_failure_and_timeout_record_receipt(self):
        out_fail = self.root / ".tmp/worker-fail"

        def failing_runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="tests failed\n")

        fail_receipt = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="claude",
            model="claude-sonnet-4-5",
            out=out_fail,
            source_env={"PATH": os.environ.get("PATH", "/usr/bin")},
            binary="/fake/claude",
            runner=failing_runner,
        )
        self.assertFalse(fail_receipt["ok"])
        self.assertEqual(fail_receipt["returncode"], 2)
        self.assertIn("tests failed", fail_receipt["error"])
        self.assertTrue((out_fail / "worker-receipt.json").is_file())

        out_timeout = self.root / ".tmp/worker-timeout"

        def timeout_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="partial", stderr="hung")

        timeout_receipt = sandbox_worker.run_sandbox_worker(
            self.root,
            spec="specs/retry.md",
            agent="codex",
            model="gpt-5.4-codex",
            out=out_timeout,
            timeout=5,
            source_env={"PATH": os.environ.get("PATH", "/usr/bin")},
            binary="/fake/codex",
            runner=timeout_runner,
        )
        self.assertFalse(timeout_receipt["ok"])
        self.assertTrue(timeout_receipt["timed_out"])
        self.assertEqual(timeout_receipt["returncode"], -1)
        self.assertIn("timed out", timeout_receipt["error"])

    def test_spec_and_delegate_skill_and_template_byte_for_byte_parity(self):
        pairs = (
            (
                ROOT / ".agents/skills/spec-and-delegate/SKILL.md",
                ROOT / "src/orca_agent_workflow/template/agents/skills/spec-and-delegate/SKILL.md",
            ),
            (
                ROOT / ".agents/skills/spec-and-delegate/references/spec-template.md",
                ROOT
                / "src/orca_agent_workflow/template/agents/skills/spec-and-delegate/references/spec-template.md",
            ),
        )
        for live, template in pairs:
            with self.subTest(path=live.relative_to(ROOT).as_posix()):
                self.assertTrue(live.is_file())
                self.assertTrue(template.is_file())
                self.assertEqual(live.read_bytes(), template.read_bytes())

        template_text = (
            ROOT / ".agents/skills/spec-and-delegate/references/spec-template.md"
        ).read_text(encoding="utf-8")
        for heading in ("## Goal", "## Invariants", "## Acceptance criteria", "## Out of scope"):
            self.assertIn(heading, template_text)
        self.assertIn("--confinement file-broker", template_text)


if __name__ == "__main__":
    unittest.main()
