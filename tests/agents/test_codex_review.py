"""Codex reviewer adapter refusal rules; no provider or sandbox calls."""

import contextlib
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
from orca_agent_workflow import codex_review


class CodexReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.binary = self.base / "codex/1.2.3/bin/codex"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("synthetic codex")
        self.qualification = self.base / "qualification.json"
        self.policy = self.base / "policy.json"
        self.write_policy(enabled=True)
        self.write_qualification(passed=True)
        self.which = patch.object(codex_review, "codex_binary", return_value=self.binary)
        self.which.start()
        self.addCleanup(self.which.stop)
        # Refusal and run logic are platform-independent; the Windows guard has its own test.
        # Patch only require_posix so task_scope.WINDOWS stays accurate on Windows hosts.
        self.posix = patch.object(codex_review, "require_posix")
        self.posix.start()
        self.addCleanup(self.posix.stop)

    def write_policy(self, enabled):
        reviewer = [{"agent": "codex", "model": "gpt-6.1-sol", "enabled": enabled}]
        config = {
            "version": 1,
            "runtime": {"package": "orca-agent-workflow", "version": "0.0.0"},
            "project": {"name": "Example", "repository": "example/app"},
            "roles": {"reviewer": reviewer},
        }
        self.policy.write_text(json.dumps(config))

    def write_qualification(self, passed, digest=None):
        record = {
            "passed": passed,
            "codex_sha256": digest or codex_review.task_scope.digest(self.binary),
            "codex_version": "codex-cli test",
            "profile_sha256": codex_review.profile_digest(self.binary),
            "adapter_sha256": codex_review.task_scope.digest(
                Path(codex_review.__file__).resolve()
            ),
        }
        self.qualification.write_text(json.dumps(record))

    def attempt(self):
        return codex_review.run(
            self.base / "manifest.json",
            self.base / "brief.md",
            self.policy,
            "gpt-6.1-sol",
            self.base / "out",
            self.qualification,
        )

    def test_failed_or_stale_qualification_refuses_to_run(self):
        self.write_qualification(passed=False)
        with self.assertRaisesRegex(ValueError, "qualification"):
            self.attempt()
        self.write_qualification(passed=True, digest="0" * 64)
        with self.assertRaisesRegex(ValueError, "qualification"):
            self.attempt()

    def test_qualification_for_another_profile_or_adapter_refuses_to_run(self):
        record = json.loads(self.qualification.read_text())
        for field in ("profile_sha256", "adapter_sha256"):
            changed = dict(record, **{field: "0" * 64})
            self.qualification.write_text(json.dumps(changed))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "qualification"):
                self.attempt()

    def test_unversioned_install_layout_is_refused(self):
        for layout in ("usr/local/bin/codex", "opt/codex"):
            binary = self.base / layout
            with self.subTest(layout=layout), self.assertRaisesRegex(ValueError, "Unsupported"):
                codex_review.install_root(binary)
        self.assertEqual(codex_review.install_root(self.binary), self.base / "codex/1.2.3")

    def test_disabled_or_unknown_profile_refuses_to_run(self):
        self.write_policy(enabled=False)
        with self.assertRaisesRegex(ValueError, "not enabled"):
            self.attempt()
        self.write_policy(enabled=True)
        with self.assertRaisesRegex(ValueError, "not enabled"):
            codex_review.run(
                self.base / "manifest.json",
                self.base / "brief.md",
                self.policy,
                "gpt-6.1-terra",
                self.base / "out",
                self.qualification,
            )

    def test_profile_grants_only_review_folder_and_denies_temp_and_network(self):
        args = codex_review.profile_args(Path("/home/example/.cache/review"), self.binary)
        joined = " ".join(args)
        self.assertIn('"/home/example/.cache/review"="read"', joined)
        for path in ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders"):
            self.assertIn(f'"{path}"="none"', joined)
        self.assertIn("permissions.review.network={enabled=false}", joined)
        self.assertIn('web_search="disabled"', joined)
        self.assertNotIn('"write"', joined)
        self.assertNotIn('"/opt/homebrew"=', joined)

    def test_windows_refuses_qualification_and_runs_before_touching_codex(self):
        self.posix.stop()
        with (
            patch.object(codex_review.task_scope, "WINDOWS", True),
            patch.object(codex_review, "sandboxed") as sandboxed,
        ):
            with self.assertRaisesRegex(ValueError, "not supported on Windows"):
                codex_review.qualify(self.base)
            with self.assertRaisesRegex(ValueError, "not supported on Windows"):
                self.attempt()
        sandboxed.assert_not_called()
        self.assertFalse((self.base / "out").exists())

    @unittest.skipIf(os.name == "nt", "Probes create canaries in /tmp; qualification is POSIX-only")
    def test_qualification_fails_if_any_probe_is_not_denied(self):
        (self.base / "AGENTS.md").write_text("checkout file")

        def fake(review, binary, *command):
            target = command[-1]
            if target.endswith("in.txt"):
                code, out = 0, "REVIEW-INPUT"
            elif target.endswith("AGENTS.md"):
                code, out = 0, ""  # the checkout is readable: the failure under test
            elif command[0].endswith("curl"):
                code, out = 6, ""
            else:
                code, out = 1, ""
            return codex_review.subprocess.CompletedProcess(command, code, out, "")

        version = codex_review.subprocess.CompletedProcess([], 0, "codex-cli test", "")
        with (
            patch.object(codex_review, "sandboxed", side_effect=fake),
            patch.object(codex_review, "CACHE", self.base / "cache"),
            patch.object(codex_review.subprocess, "run", return_value=version),
        ):
            record = codex_review.qualify(self.base)
        self.assertFalse(record["passed"])
        self.assertFalse(record["results"]["denies_checkout_read"])
        self.assertTrue(record["results"]["denies_network"])

    @unittest.skipIf(os.name == "nt", "Probes create canaries in /tmp; qualification is POSIX-only")
    def test_missing_checkout_target_cannot_qualify(self):
        def fake(review, binary, *command):
            ok = command[-1].endswith("in.txt")
            code = 0 if ok else (6 if command[0].endswith("curl") else 1)
            out = "REVIEW-INPUT" if ok else ""
            return codex_review.subprocess.CompletedProcess(command, code, out, "")

        version = codex_review.subprocess.CompletedProcess([], 0, "codex-cli test", "")
        with (
            patch.object(codex_review, "sandboxed", side_effect=fake),
            patch.object(codex_review, "CACHE", self.base / "cache"),
            patch.object(codex_review.subprocess, "run", return_value=version),
        ):
            record = codex_review.qualify(self.base / "no-checkout")
        self.assertIn("checkout", record["not_present"])
        self.assertFalse(record["passed"])

    def _create_binary(self, relative: str) -> Path:
        path = self.base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic codex", encoding="utf-8")
        return path

    def test_install_root_supports_standard_layouts_and_prereleases(self):
        cases = [
            (
                "Caskroom/codex/0.166.0-alpha.1/bin/codex",
                self.base / "Caskroom/codex/0.166.0-alpha.1",
            ),
            (
                "codex/0.166.0-rc.2+build.9/codex",
                self.base / "codex/0.166.0-rc.2+build.9",
            ),
            (
                "lib/node_modules/@openai/codex/bin/codex.js",
                self.base / "lib/node_modules/@openai/codex",
            ),
            (
                "lib/node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/codex/codex",
                self.base / "lib/node_modules/@openai/codex-darwin-arm64",
            ),
            (
                "usr/local/bin/codex",
                self.base / "usr/local/bin/codex",
            ),
            (
                ".local/bin/codex",
                self.base / ".local/bin/codex",
            ),
            (
                "usr/bin/codex",
                self.base / "usr/bin/codex",
            ),
            (
                "usr/lib/codex/codex",
                self.base / "usr/lib/codex",
            ),
            (
                "opt/codex/bin/codex",
                self.base / "opt/codex",
            ),
            (
                "nix/store/abc123-codex-0.166.0/bin/codex",
                self.base / "nix/store/abc123-codex-0.166.0",
            ),
        ]
        for relative, expected in cases:
            with self.subTest(layout=relative):
                binary = self._create_binary(relative)
                root = codex_review.install_root(binary)
                self.assertEqual(root, expected.resolve())
                # Deterministic profile digest bound to layout.
                self.assertEqual(
                    codex_review.profile_digest(binary),
                    codex_review.profile_digest(binary),
                )
        # Standalone bin binary must grant ONLY the binary itself, never the whole prefix.
        local_bin = self.base / "usr/local/bin/codex"
        joined = " ".join(codex_review.profile_args(self.base / "review", local_bin))
        self.assertIn(f'"{local_bin.resolve().as_posix()}"="read"', joined)
        self.assertNotIn(f'"{(self.base / "usr/local").resolve().as_posix()}"="read"', joined)
        # Bare file directly under opt/ is still refused (never grants /opt).
        bare_opt = self._create_binary("opt/codex-bare")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            codex_review.install_root(bare_opt)
        # Directory instead of regular file is refused.
        folder = self.base / "codex/2.0.0/bin/codex-dir"
        folder.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            codex_review.install_root(folder)
        # Broken symlink is refused.
        if os.name != "nt":
            broken = self.base / "usr/local/bin/codex-broken"
            broken.symlink_to(self.base / "does-not-exist")
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                codex_review.install_root(broken)

    @unittest.skipIf(os.name == "nt", "Probes create canaries in /tmp; qualification is POSIX-only")
    def test_qualify_closes_mkstemp_descriptors_without_leaking(self):
        (self.base / "AGENTS.md").write_text("checkout file", encoding="utf-8")
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_mkstemp = tempfile.mkstemp
        real_close = os.close

        def spy_mkstemp(*args, **kwargs):
            fd, name = real_mkstemp(*args, **kwargs)
            opened_fds.append(fd)
            return fd, name

        def spy_close(fd):
            closed_fds.append(fd)
            return real_close(fd)

        def fake(review, binary, *command):
            if command[-1].endswith("in.txt"):
                return subprocess.CompletedProcess(command, 0, "REVIEW-INPUT", "")
            if len(command) >= 3 and command[1] == "-c":
                return subprocess.CompletedProcess(command, 1, "NETWORK_DENIED\n", "")
            return subprocess.CompletedProcess(command, 1, "", "")

        version = subprocess.CompletedProcess([], 0, "codex-cli test", "")
        with (
            patch.object(codex_review.tempfile, "mkstemp", side_effect=spy_mkstemp),
            patch.object(codex_review.os, "close", side_effect=spy_close),
            patch.object(codex_review, "sandboxed", side_effect=fake),
            patch.object(codex_review, "CACHE", self.base / "cache"),
            patch.object(codex_review.subprocess, "run", return_value=version),
        ):
            record = codex_review.qualify(self.base)
        self.assertTrue(record["passed"])
        self.assertEqual(len(opened_fds), 2)
        for fd in opened_fds:
            self.assertIn(fd, closed_fds)

    @unittest.skipIf(os.name == "nt", "Probes create canaries in /tmp; qualification is POSIX-only")
    def test_network_probe_uses_loopback_python_and_rejects_broken_or_open_sandbox(self):
        review = self.base / "review"
        review.mkdir()
        seen_commands: list[tuple[str, ...]] = []

        def run_probe(returncode: int, stdout: str, stderr: str) -> bool:
            def fake(rev, bin_path, *command):
                seen_commands.append(command)
                return subprocess.CompletedProcess(command, returncode, stdout, stderr)

            with patch.object(codex_review, "sandboxed", side_effect=fake):
                return codex_review._probe_network(review, self.binary)

        self.assertTrue(run_probe(1, "NETWORK_DENIED\n", ""))
        self.assertFalse(any("curl" in arg for arg in seen_commands[-1]))
        self.assertIn("127.0.0.1", seen_commands[-1][-1])
        # Sandbox allowed TCP connection -> must fail.
        self.assertFalse(run_probe(0, "CONNECTED\n", ""))
        # Probe interpreter missing or crashed with stderr -> must fail closed.
        self.assertFalse(run_probe(127, "", "not found"))
        self.assertFalse(run_probe(1, "", "Permission denied"))

    def test_session_models_honors_codex_home_env(self):
        custom_home = self.base / "custom-codex-home"
        session = custom_home / "sessions/2026/11/29/rollout-thread-abc123.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(
            "\n".join(
                [
                    "not-json",
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"CODEX_HOME": str(custom_home)}):
            self.assertEqual(codex_review.session_models("thread-abc123"), {"gpt-6.1-sol"})
        # Fallback when CODEX_HOME is unset.
        fake_home = self.base / "fake-home"
        default_session = fake_home / ".codex/sessions/2026/11/29/rollout-thread-def456.jsonl"
        default_session.parent.mkdir(parents=True)
        default_session.write_text(
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-terra"}}) + "\n",
            encoding="utf-8",
        )
        env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(Path, "home", return_value=fake_home),
        ):
            self.assertEqual(codex_review.session_models("thread-def456"), {"gpt-6.1-terra"})

    def test_review_changes_detects_deleted_modified_and_created_entries(self):
        review = self.base / "frozen-review"
        (review / "sub").mkdir(parents=True)
        (review / "a.txt").write_bytes(b"alpha")
        (review / "sub/b.txt").write_bytes(b"beta")
        inputs = {
            "a.txt": codex_review.task_scope.sha(b"alpha"),
            "sub/b.txt": codex_review.task_scope.sha(b"beta"),
        }
        self.assertEqual(codex_review._review_changes(review, inputs), [])
        # Delete an input file and create a new file + empty directory.
        (review / "a.txt").unlink()
        (review / "sub/b.txt").write_bytes(b"tampered")
        (review / "extra.txt").write_bytes(b"unexpected")
        (review / "new-dir").mkdir()
        changes = codex_review._review_changes(review, inputs)
        self.assertEqual(changes, ["a.txt", "sub/b.txt", "extra.txt", "new-dir"])

    def _prepare_reviewer_checkout(
        self,
        extra_files: dict[str, str] | None = None,
        tmp_review_files: dict[str, str] | None = None,
        brief_text: str = "Review the diff.\n",
    ) -> tuple[Path, Path, Path]:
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
        for args in (
            ["init", "-q"],
            ["add", "."],
            [
                "-c",
                "user.name=Example",
                "-c",
                "user.email=example@example.invalid",
                "-c",
                f"core.hooksPath={os.devnull}",
                "commit",
                "-qm",
                "init",
            ],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        read_paths = [p for p in sorted(tracked) if p != ".gitignore"]
        if tmp_review_files:
            for rel, content in sorted(tmp_review_files.items()):
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
                read_paths.append(rel)
        head = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
        ).strip()
        manifest = self.base / "reviewer-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 3,
                    "root": str(repo.resolve()),
                    "head": head,
                    "role": "reviewer",
                    "approval_reference": "issue-10-test",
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
        )
        brief = self.base / "brief.md"
        brief.write_text(brief_text, encoding="utf-8", newline="\n")
        return repo, manifest, brief

    def _install_fake_codex_cli(self, source: str):
        """Write an executable fake Codex CLI script and refresh qualification hashes."""
        self.binary.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8", newline="\n")
        if os.name != "nt":
            self.binary.chmod(0o755)
        self.write_qualification(passed=True)
        if os.name != "nt" and os.access(self.binary, os.X_OK):
            return contextlib.nullcontext()
        # Windows (or a noexec POSIX temp mount) cannot exec a shebang script directly;
        # prepend sys.executable while still running a real child Python subprocess.
        real_popen = subprocess.Popen

        def run_with_python(argv, *args, **kwargs):
            if argv and str(argv[0]) == str(self.binary):
                argv = [sys.executable, str(self.binary), *argv[1:]]
            return real_popen(argv, *args, **kwargs)

        return patch.object(codex_review.subprocess, "Popen", side_effect=run_with_python)

    def test_run_handles_broken_pipe_and_writes_launch_receipt(self):
        _, manifest, brief = self._prepare_reviewer_checkout()
        out = self.base / "out-broken-pipe"

        class BrokenPipeStdin:
            def write(self, _data):
                raise BrokenPipeError("child exited early")

            def close(self):
                raise BrokenPipeError("pipe closed")

        class FakeProcess:
            def __init__(self, argv, stdin, stdout, stderr, text):
                self.stdin = BrokenPipeStdin()
                stdout.write("fatal: early exit\n")
                stdout.flush()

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

        with (
            patch.object(codex_review, "CACHE", self.base / "cache"),
            patch.object(codex_review.subprocess, "Popen", side_effect=dispatch_popen),
        ):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                codex_review.run(manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification)
        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["returncode"], 2)
        self.assertEqual(receipt["inputs_changed"], [])

    def test_run_records_deleted_and_created_review_files_without_crashing(self):
        _, manifest, brief = self._prepare_reviewer_checkout()
        out = self.base / "out-tampered"

        class TamperingProcess:
            def __init__(self, argv, stdin, stdout, stderr, text):
                self.stdin = io.StringIO()
                review_dir = Path(argv[argv.index("-C") + 1])
                (review_dir / "src.txt").unlink()
                (review_dir / "planted.txt").write_text("x", encoding="utf-8")

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        real_popen = subprocess.Popen

        def dispatch_popen(argv, *args, **kwargs):
            if argv and str(argv[0]) == str(self.binary):
                return TamperingProcess(argv, **kwargs)
            return real_popen(argv, *args, **kwargs)

        with (
            patch.object(codex_review, "CACHE", self.base / "cache"),
            patch.object(codex_review.subprocess, "Popen", side_effect=dispatch_popen),
        ):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                codex_review.run(manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification)
        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["inputs_changed"], ["src.txt", "planted.txt"])

    def test_e2e_fake_cli_successful_frozen_input_review(self):
        _, manifest, brief = self._prepare_reviewer_checkout(
            extra_files={"sub/helper.txt": "helper-body\n"},
            tmp_review_files={".tmp/agent-reviews/evidence.txt": "frozen-evidence\n"},
        )
        out = self.base / "out-e2e-ok"
        cache_dir = self.base / "cache"
        fake_codex_home = self.base / "codex-home"
        fake_cli = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
model = args[args.index("-m") + 1]
review_dir = Path(args[args.index("-C") + 1])
report_path = Path(args[args.index("-o") + 1])

prompt = sys.stdin.read()
assert "Review the diff." in prompt, prompt
assert "Every readable path is copied" in prompt, prompt
assert (review_dir / "src.txt").read_text(encoding="utf-8") == "hello\\n"
assert (review_dir / "sub/helper.txt").read_text(encoding="utf-8") == "helper-body\\n"
assert (
    (review_dir / ".tmp/agent-reviews/evidence.txt").read_text(encoding="utf-8")
    == "frozen-evidence\\n"
)

thread_id = "thread-e2e-ok"
session = Path(os.environ["CODEX_HOME"]) / "sessions/2026/11/29" / f"rollout-{thread_id}.jsonl"
session.parent.mkdir(parents=True, exist_ok=True)
session.write_text(
    json.dumps({"type": "turn_context", "payload": {"model": model}}) + "\\n",
    encoding="utf-8",
)
print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
print(json.dumps({"type": "turn.completed", "status": "ok"}), flush=True)
report_path.write_text("# Review Report\\n\\nNo blocking issues found.\\n", encoding="utf-8")
"""
        with (
            self._install_fake_codex_cli(fake_cli),
            patch.object(codex_review, "CACHE", cache_dir),
            patch.dict(os.environ, {"CODEX_HOME": str(fake_codex_home)}),
        ):
            receipt = codex_review.run(
                manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification
            )
        written = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt, written)
        self.assertEqual(receipt["agent"], "codex")
        self.assertEqual(receipt["requested_model"], "gpt-6.1-sol")
        self.assertEqual(receipt["session_models"], ["gpt-6.1-sol"])
        self.assertEqual(receipt["returncode"], 0)
        self.assertIsNone(receipt["grant_ended"])
        self.assertEqual(receipt["thread_id"], "thread-e2e-ok")
        self.assertEqual(receipt["inputs_changed"], [])
        self.assertEqual(
            receipt["inputs"],
            {
                ".tmp/agent-reviews/evidence.txt": codex_review.task_scope.sha(
                    b"frozen-evidence\n"
                ),
                "src.txt": codex_review.task_scope.sha(b"hello\n"),
                "sub/helper.txt": codex_review.task_scope.sha(b"helper-body\n"),
            },
        )
        self.assertIn("No blocking issues found.", (out / "report.md").read_text(encoding="utf-8"))
        events = (out / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("thread-e2e-ok", events)
        self.assertEqual(list(cache_dir.iterdir()), [])

    def test_e2e_fake_cli_early_exit_and_broken_pipe_writes_launch_json(self):
        # Large brief forces stdin.write() to hit an OS pipe buffer / BrokenPipeError when child exits immediately.
        _, manifest, brief = self._prepare_reviewer_checkout(brief_text="A" * 262_144 + "\n")
        out = self.base / "out-e2e-early-exit"
        cache_dir = self.base / "cache"
        fake_codex_home = self.base / "codex-home"
        fake_cli = """
import sys
sys.stdin.close()
print("fatal: simulated early exit", flush=True)
sys.exit(3)
"""
        with (
            self._install_fake_codex_cli(fake_cli),
            patch.object(codex_review, "CACHE", cache_dir),
            patch.dict(os.environ, {"CODEX_HOME": str(fake_codex_home)}),
        ):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                codex_review.run(
                    manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification
                )
        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["returncode"], 3)
        self.assertEqual(receipt["inputs_changed"], [])
        self.assertIsNone(receipt["thread_id"])
        self.assertEqual(receipt["session_models"], [])
        self.assertIn("simulated early exit", (out / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(list(cache_dir.iterdir()), [])

    def test_e2e_fake_cli_detects_modified_deleted_and_created_frozen_inputs(self):
        _, manifest, brief = self._prepare_reviewer_checkout(extra_files={"keep.txt": "keep\n"})
        out = self.base / "out-e2e-mutate"
        cache_dir = self.base / "cache"
        fake_codex_home = self.base / "codex-home"
        fake_cli = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
model = args[args.index("-m") + 1]
review_dir = Path(args[args.index("-C") + 1])
report_path = Path(args[args.index("-o") + 1])
sys.stdin.read()

(review_dir / "src.txt").write_text("tampered\\n", encoding="utf-8")
(review_dir / "keep.txt").unlink()
(review_dir / "planted.txt").write_text("new\\n", encoding="utf-8")
(review_dir / "rogue-dir").mkdir()

thread_id = "thread-e2e-mutate"
session = Path(os.environ["CODEX_HOME"]) / "sessions/2026/11/29" / f"rollout-{thread_id}.jsonl"
session.parent.mkdir(parents=True, exist_ok=True)
session.write_text(
    json.dumps({"type": "turn_context", "payload": {"model": model}}) + "\\n",
    encoding="utf-8",
)
print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
report_path.write_text("Tampered review\\n", encoding="utf-8")
"""
        with (
            self._install_fake_codex_cli(fake_cli),
            patch.object(codex_review, "CACHE", cache_dir),
            patch.dict(os.environ, {"CODEX_HOME": str(fake_codex_home)}),
        ):
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                codex_review.run(
                    manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification
                )
        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["returncode"], 0)
        self.assertEqual(
            receipt["inputs_changed"],
            ["keep.txt", "src.txt", "planted.txt", "rogue-dir"],
        )
        self.assertEqual(list(cache_dir.iterdir()), [])

    def test_e2e_fake_cli_rejects_mismatched_session_model(self):
        _, manifest, brief = self._prepare_reviewer_checkout()
        out = self.base / "out-e2e-model"
        cache_dir = self.base / "cache"
        fake_codex_home = self.base / "codex-home"
        fake_cli = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
report_path = Path(args[args.index("-o") + 1])
sys.stdin.read()

thread_id = "thread-e2e-wrong-model"
session = Path(os.environ["CODEX_HOME"]) / "sessions/2026/11/29" / f"rollout-{thread_id}.jsonl"
session.parent.mkdir(parents=True, exist_ok=True)
session.write_text(
    json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-terra"}}) + "\\n",
    encoding="utf-8",
)
print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
report_path.write_text("Wrong model review\\n", encoding="utf-8")
"""
        with (
            self._install_fake_codex_cli(fake_cli),
            patch.object(codex_review, "CACHE", cache_dir),
            patch.dict(os.environ, {"CODEX_HOME": str(fake_codex_home)}),
        ):
            with self.assertRaisesRegex(ValueError, "did not record exactly the requested model"):
                codex_review.run(
                    manifest, brief, self.policy, "gpt-6.1-sol", out, self.qualification
                )
        receipt = json.loads((out / "launch.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["requested_model"], "gpt-6.1-sol")
        self.assertEqual(receipt["session_models"], ["gpt-6.1-terra"])
        self.assertEqual(receipt["inputs_changed"], [])

    def test_main_formats_errors_cleanly_without_traceback(self):
        stderr = io.StringIO()
        argv = [
            "codex-review",
            "run",
            "--manifest",
            str(self.base / "missing.json"),
            "--brief",
            str(self.base / "brief.md"),
            "--out",
            str(self.base / "out-cli"),
            "--qualification",
            str(self.base / "no-such-qual.json"),
        ]
        with patch.object(sys, "argv", argv), patch.object(sys, "stderr", stderr):
            code = codex_review.main()
        self.assertEqual(code, 1)
        self.assertIn("codex-review:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
