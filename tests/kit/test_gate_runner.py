"""Check trusted input selection and concrete runtime isolation arguments."""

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
sys.path.insert(0, os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src"))
from orca_agent_workflow import run_gates as runner  # noqa: E402


def committed(gates, **extra):
    """The trusted ref's .agents/workflow.json with this gate section."""
    payload = {
        "version": 1,
        "runtime": {"package": "orca-agent-workflow", "version": "0.0.0"},
        "project": {"name": "Example", "repository": "example/app"},
        "roles": {},
        "gates": gates,
    }
    payload.update(extra)
    return json.dumps(payload).encode()


class GateRunnerTests(unittest.TestCase):
    def test_configuration_and_build_inputs_come_from_one_frozen_ref(self):
        calls = []
        data = {
            "dockerfile": "Dockerfile",
            "inputs": ["requirements.txt"],
            "timeout_seconds": 30,
            "memory": "1g",
        }

        def git(root, *args):
            calls.append(args)
            if args[0] == "rev-parse":
                return ("a" * 40).encode()
            if args[-1].endswith(":.agents/workflow.json"):
                return committed(data)
            return b"trusted bytes"

        with patch.object(runner.task_scope, "git_bytes", side_effect=git):
            config, files = runner.trusted_config(Path("/example"), "origin/main")
            self.assertEqual(config, data)
            self.assertEqual(set(files), {"Dockerfile", "requirements.txt"})
            self.assertTrue(all(args[1].startswith("a" * 40 + ":") for args in calls[1:]))
            # No dockerfile: the pinned runtime's own image, never a file from the branch.
            data = {"dockerfile": None, "inputs": []}
            config, files = runner.trusted_config(Path("/example"), "origin/main")
            self.assertEqual(files["Dockerfile"], runner.DEFAULT_DOCKERFILE.read_bytes())
            self.assertEqual(config["dockerfile"], "Dockerfile")
            # A runtime inside the checkout (kit source, vendored copy) is the branch's own:
            # its image is read from the trusted ref, never from the working tree.
            with tempfile.TemporaryDirectory() as folder:
                checkout = Path(folder).resolve()
                inside = checkout / ".agents/runtime/orca_agent_workflow/gate.Dockerfile"
                inside.parent.mkdir(parents=True)
                inside.write_bytes(b"FROM branch-controlled")
                with patch.object(runner, "DEFAULT_DOCKERFILE", inside):
                    _, files = runner.trusted_config(checkout, "origin/main")
                self.assertEqual(files["Dockerfile"], b"trusted bytes")
                self.assertIn(
                    ("show", "a" * 40 + ":.agents/runtime/orca_agent_workflow/gate.Dockerfile"),
                    calls,
                )
            data = {"dockerfile": None, "inputs": ["Dockerfile"]}
            with self.assertRaisesRegex(ValueError, "gates.dockerfile"):
                runner.trusted_config(Path("/example"), "origin/main")

    def test_build_path_traversal_and_unbounded_timeout_are_refused(self):
        for changes in (
            {"inputs": ["../outside"]},
            {"timeout_seconds": 0},
            {"timeout_seconds": True},
            {"memory": "unlimited"},
            {"memory": 1024},
            {"work_tmpfs_size": "unlimited"},
            {"work_tmpfs_size": "0m"},
            {"work_tmpfs_size": "512m,exec"},
            {"work_tmpfs_size": "1g;id"},
            {"work_tmpfs_size": 512},
        ):
            data = {"dockerfile": "Dockerfile", "inputs": [], **changes}

            def git(root, *args):
                if args[0] == "rev-parse":
                    return ("a" * 40).encode()
                return committed(data) if args[-1].endswith(":.agents/workflow.json") else b"x"

            with self.subTest(changes=changes), patch.object(
                runner.task_scope, "git_bytes", side_effect=git
            ):
                with self.assertRaises(ValueError):
                    runner.trusted_config(Path("/example"), "main")

    def test_image_tag_ignores_unrelated_workflow_changes_and_tracks_build_inputs(self):
        def load_tag(gates, extra_workflow, blobs):
            def git(root, *args):
                if args[0] == "rev-parse":
                    return ("b" * 40).encode()
                target = args[-1].split(":", 1)[1]
                if target == ".agents/workflow.json":
                    return committed(gates, **extra_workflow)
                return blobs[target]

            with patch.object(runner.task_scope, "git_bytes", side_effect=git):
                config, files = runner.trusted_config(Path("/example"), "origin/main")
            return runner.image_tag(config, files)

        base_gates = {
            "dockerfile": "Dockerfile",
            "inputs": ["requirements.txt"],
            "timeout_seconds": 300,
            "memory": "2g",
            "work_tmpfs_size": "512m",
        }
        base_blobs = {
            "Dockerfile": b"FROM python:3.11-slim\n",
            "requirements.txt": b"pytest==8.0.0\n",
        }
        tag_a = load_tag(
            base_gates,
            {
                "roles": {"planner": [{"agent": "claude", "enabled": True}]},
                "max_fix_rounds": 2,
                "sensitive_patterns": [],
                "project": {
                    "name": "Example",
                    "repository": "example/app",
                    "checks": ["python3 -m unittest"],
                },
            },
            base_blobs,
        )
        tag_b = load_tag(
            {
                **base_gates,
                "timeout_seconds": 600,
                "memory": "4g",
                "work_tmpfs_size": "1g",
                "note": "updated runtime limits",
            },
            {
                "roles": {"planner": [{"agent": "codex", "enabled": True}]},
                "max_fix_rounds": 5,
                "sensitive_patterns": ["deploy/**"],
                "project": {
                    "name": "Example",
                    "repository": "example/app",
                    "checks": ["pytest -q"],
                },
            },
            base_blobs,
        )
        self.assertEqual(tag_a, tag_b)

        tag_changed_dockerfile = load_tag(
            base_gates,
            {},
            {**base_blobs, "Dockerfile": b"FROM python:3.12-slim\n"},
        )
        self.assertNotEqual(tag_a, tag_changed_dockerfile)

        tag_changed_input = load_tag(
            base_gates,
            {},
            {**base_blobs, "requirements.txt": b"pytest==8.1.0\n"},
        )
        self.assertNotEqual(tag_a, tag_changed_input)

        tag_changed_path = load_tag(
            {**base_gates, "dockerfile": "docker/gate.Dockerfile"},
            {},
            {
                "docker/gate.Dockerfile": base_blobs["Dockerfile"],
                "requirements.txt": base_blobs["requirements.txt"],
            },
        )
        self.assertNotEqual(tag_a, tag_changed_path)

        tag_added_input = load_tag(
            {**base_gates, "inputs": ["requirements.txt", "pyproject.toml"]},
            {},
            {**base_blobs, "pyproject.toml": b"[project]\nname = 'app'\n"},
        )
        self.assertNotEqual(tag_a, tag_added_input)

    @staticmethod
    def listing(names, executable=(), modes=None, untracked=()):
        """Fake `git ls-files`: plain names, or index entries for `-s`."""
        modes = dict(modes or {})
        untracked_set = set(untracked)

        def git(root, *args):
            if "-s" in args:
                lines = []
                for n in names:
                    if n in untracked_set:
                        continue
                    mode = modes.get(n, "100755" if n in executable else "100644")
                    lines.append(f"{mode} {'0' * 40} 0\t{n}\0".encode())
                return b"".join(lines)
            return b"".join(n.encode() + b"\0" for n in names)

        return git

    def test_snapshot_omits_credentials_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "code.py").write_text("safe")
            (root / ".env").write_text("synthetic secret")
            with patch.object(runner, "git", side_effect=self.listing(["code.py", ".env"])):
                data = runner.checkout_archive(root)
            with runner.tarfile.open(fileobj=io.BytesIO(data)) as archive:
                self.assertEqual(archive.getnames(), ["code.py"])
            try:
                (root / "link").symlink_to(root / "code.py")
            except OSError:
                self.skipTest("Creating symlinks needs Windows Developer Mode or admin rights")
            with patch.object(runner, "git", side_effect=self.listing(["link"])):
                with self.assertRaisesRegex(ValueError, "regular files"):
                    runner.checkout_archive(root)

    def test_snapshot_takes_executable_bits_from_the_git_index(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "test.sh").write_text("#!/bin/sh\n")
            (root / "notes.md").write_text("notes\n")
            (root / "test.sh").chmod(0o644)  # what a Windows working tree reports
            git = self.listing(["test.sh", "notes.md"], executable={"test.sh"})
            with patch.object(runner, "git", side_effect=git):
                data = runner.checkout_archive(root)
            with runner.tarfile.open(fileobj=io.BytesIO(data)) as archive:
                modes = {m.name: m.mode for m in archive.getmembers()}
        self.assertEqual(modes, {"test.sh": 0o755, "notes.md": 0o644})

    def test_default_ref_is_the_remotes_default_branch(self):
        with patch.object(runner, "git", return_value=b"origin/master\n"):
            self.assertEqual(runner.default_ref(Path("/example")), "origin/master")
        missing = subprocess.CalledProcessError(128, ["git"])
        with patch.object(runner, "git", side_effect=missing):
            with self.assertRaisesRegex(ValueError, "pass --ref"):
                runner.default_ref(Path("/example"))

    def test_gate_has_no_mounts_or_env_forwarding_and_cleans_owned_name_on_timeout(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[1] == "run":
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(runner.subprocess, "run", side_effect=run):
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.run_gate("image", b"snapshot", "check", {"timeout_seconds": 1})
        argv, kwargs = calls[0]
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertIn("--read-only", argv)
        self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        self.assertFalse(set(argv) & {"--mount", "-v", "--volume", "-e", "--env", "--env-file"})
        self.assertEqual(kwargs["input"], b"snapshot")
        self.assertEqual(calls[1][0], ["docker", "rm", "--force", argv[argv.index("--name") + 1]])

    def test_remote_docker_endpoint_is_refused(self):
        with patch.dict(runner.os.environ, {"DOCKER_HOST": "tcp://example.invalid:2375"}):
            with self.assertRaisesRegex(ValueError, "local Docker"):
                runner.ensure_local_docker()

    def test_snapshot_allows_tracked_fixtures_and_warns_on_omitted_tracked_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            tracked_allowed = [
                "data/fixtures.json",
                "backups/schema.sql",
                "dumps/sample.dump",
                "tests/fixtures/cert.pem",
                "tests/fixtures/test.key",
                "tests/fixtures/old.bak",
                "tests/fixtures/sample.dump",
            ]
            tracked_excluded = [
                ".env",
                ".env.local",
                ".aws/credentials",
                ".ssh/id_rsa",
                ".tmp/review.md",
                ".npmrc",
            ]
            untracked_allowed = ["data/new_fixture.json", "src/new_module.py"]
            untracked_excluded = [
                "secret.pem",
                "private.key",
                "backups/local.sql",
                "dumps/local.dump",
                ".env.dev",
            ]
            all_files = tracked_allowed + tracked_excluded + untracked_allowed + untracked_excluded
            for rel in all_files:
                file_path = root / rel
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_text(f"content:{rel}")
            stderr = io.StringIO()
            git = self.listing(all_files, untracked=untracked_allowed + untracked_excluded)
            with patch.object(runner, "git", side_effect=git), contextlib.redirect_stderr(stderr):
                data = runner.checkout_archive(root)
            with runner.tarfile.open(fileobj=io.BytesIO(data)) as archive:
                names = set(archive.getnames())
            self.assertEqual(names, set(tracked_allowed + untracked_allowed))
            warnings = stderr.getvalue()
            for rel in tracked_excluded:
                self.assertIn(rel, warnings)
            for rel in untracked_excluded:
                self.assertNotIn(rel, warnings)

    def test_snapshot_skips_git_submodules_with_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app.py").write_text("print('ok')\n")
            (root / "vendor" / "submod").mkdir(parents=True)
            stderr = io.StringIO()
            git = self.listing(
                ["app.py", "vendor/submod"],
                modes={"vendor/submod": "160000"},
            )
            with patch.object(runner, "git", side_effect=git), contextlib.redirect_stderr(stderr):
                data = runner.checkout_archive(root)
            with runner.tarfile.open(fileobj=io.BytesIO(data)) as archive:
                self.assertEqual(archive.getnames(), ["app.py"])
            self.assertIn("vendor/submod", stderr.getvalue())
            self.assertIn("submodule", stderr.getvalue())

    def test_snapshot_preserves_safe_relative_symlinks_and_rejects_escaping_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "code.py").write_text("safe")
            (root / "sub").mkdir()
            (root / "sub" / "helper.py").write_text("helper")
            (root / ".env").write_text("synthetic secret")
            try:
                (root / "alias.py").symlink_to("code.py")
                (root / "sub" / "parent_code.py").symlink_to("../code.py")
                (root / "secret_link").symlink_to(".env")
            except OSError:
                self.skipTest("Creating symlinks needs Windows Developer Mode or admin rights")
            stderr = io.StringIO()
            git = self.listing(
                ["code.py", "sub/helper.py", "alias.py", "sub/parent_code.py", "secret_link"],
                modes={
                    "alias.py": "120000",
                    "sub/parent_code.py": "120000",
                    "secret_link": "120000",
                },
            )
            with patch.object(runner, "git", side_effect=git), contextlib.redirect_stderr(stderr):
                data = runner.checkout_archive(root)
            with runner.tarfile.open(fileobj=io.BytesIO(data)) as archive:
                members = {m.name: m for m in archive.getmembers()}
            self.assertEqual(
                set(members),
                {"code.py", "sub/helper.py", "alias.py", "sub/parent_code.py"},
            )
            self.assertTrue(members["alias.py"].issym())
            self.assertEqual(members["alias.py"].linkname, "code.py")
            self.assertTrue(members["sub/parent_code.py"].issym())
            self.assertEqual(members["sub/parent_code.py"].linkname, "../code.py")
            self.assertIn("secret_link", stderr.getvalue())

            # Relative symlinks escaping the repository root must be rejected.
            (root / "escape").symlink_to("../outside.txt")
            with patch.object(runner, "git", side_effect=self.listing(["escape"])):
                with self.assertRaisesRegex(ValueError, "regular files"):
                    runner.checkout_archive(root)

            # Chained symlinks escaping the repository root must be rejected.
            (root / "chain").symlink_to("escape")
            with patch.object(runner, "git", side_effect=self.listing(["chain"])):
                with self.assertRaisesRegex(ValueError, "regular files"):
                    runner.checkout_archive(root)

            # A symlinked parent directory must be rejected.
            (root / "linked_dir").symlink_to("sub")
            with patch.object(runner, "git", side_effect=self.listing(["linked_dir/helper.py"])):
                with self.assertRaisesRegex(ValueError, "regular files"):
                    runner.checkout_archive(root)

    def test_gate_mounts_writable_home_and_supports_work_tmpfs_size(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(runner.subprocess, "run", side_effect=run):
            runner.run_gate("image", b"snapshot", "check", {})
            runner.run_gate("image", b"snapshot", "check", {"work_tmpfs_size": "2g"})

        default_argv = calls[0]
        default_tmpfs = [
            default_argv[i + 1]
            for i, arg in enumerate(default_argv)
            if arg == "--tmpfs"
        ]
        self.assertIn("/work:rw,nosuid,nodev,size=512m,uid=10001,gid=10001", default_tmpfs)
        self.assertIn(
            f"{runner.GATE_HOME}:rw,nosuid,nodev,size=256m,uid=10001,gid=10001",
            default_tmpfs,
        )
        self.assertIn("/tmp:rw,nosuid,nodev,size=256m,mode=1777", default_tmpfs)
        self.assertFalse(
            set(default_argv) & {"--mount", "-v", "--volume", "-e", "--env", "--env-file"}
        )
        shell_cmd = default_argv[default_argv.index("-c") + 1]
        self.assertIn(f"export HOME={runner.GATE_HOME}", shell_cmd)

        custom_argv = calls[2]
        custom_tmpfs = [
            custom_argv[i + 1]
            for i, arg in enumerate(custom_argv)
            if arg == "--tmpfs"
        ]
        self.assertIn("/work:rw,nosuid,nodev,size=2g,uid=10001,gid=10001", custom_tmpfs)

        # Injection attempts in work_tmpfs_size must be refused before invoking docker.
        for bad_size in ("512m,exec", "1g,suid", "512m;id", "0m", 512, "512m\n"):
            with self.subTest(bad_size=bad_size), patch.object(
                runner.subprocess, "run"
            ) as mocked_run:
                with self.assertRaisesRegex(ValueError, "work_tmpfs_size"):
                    runner.run_gate("image", b"snapshot", "check", {"work_tmpfs_size": bad_size})
                mocked_run.assert_not_called()

    def test_local_docker_host_bypasses_context_inspect_and_rejects_remote_endpoints(self):
        for local_host in (
            "unix:///var/run/docker.sock",
            "unix:///Users/example/.colima/default/docker.sock",
            "npipe:////./pipe/docker_engine",
            "npipe://./pipe/docker_engine",
        ):
            with self.subTest(local_host=local_host), patch.dict(
                runner.os.environ, {"DOCKER_HOST": local_host}
            ), patch.object(runner.subprocess, "run") as mocked_run:
                runner.ensure_local_docker()
                mocked_run.assert_not_called()

        for bad_host in (
            "tcp://example.invalid:2375",
            "ssh://dev@example.invalid",
            "unix://",
            "unix:///",
            "unix://remote.invalid/docker.sock",
            "npipe:////remote.invalid/pipe/docker_engine",
            "npipe:////./pipe/",
        ):
            with self.subTest(bad_host=bad_host), patch.dict(
                runner.os.environ, {"DOCKER_HOST": bad_host}
            ), patch.object(runner.subprocess, "run") as mocked_run:
                with self.assertRaisesRegex(ValueError, "local Docker"):
                    runner.ensure_local_docker()
                mocked_run.assert_not_called()

        # Without DOCKER_HOST, fall back to inspecting the active Docker context.
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        local_ctx = json.dumps(
            [{"Endpoints": {"docker": {"Host": "unix:///var/run/docker.sock"}}}]
        )
        remote_ctx = json.dumps(
            [{"Endpoints": {"docker": {"Host": "ssh://dev@example.invalid"}}}]
        )
        with patch.dict(runner.os.environ, env, clear=True):
            with patch.object(
                runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["docker"], 0, stdout=local_ctx),
            ) as mocked_run:
                runner.ensure_local_docker()
                mocked_run.assert_called_once()
            with patch.object(
                runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["docker"], 0, stdout=remote_ctx),
            ):
                with self.assertRaisesRegex(ValueError, "local Docker"):
                    runner.ensure_local_docker()

    def test_main_builds_missing_image_and_runs_self_test_and_checks_with_isolation(self):
        self.addCleanup(setattr, runner, "DOCKER", runner.DOCKER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = {
                "dockerfile": "docker/gate.Dockerfile",
                "inputs": ["requirements.txt"],
                "timeout_seconds": 60,
                "memory": "1g",
                "work_tmpfs_size": "512m",
            }
            files = {
                "docker/gate.Dockerfile": b"FROM python:3.11-slim\n",
                "requirements.txt": b"example==1.0.0\n",
            }
            expected_tag = runner.image_tag(config, files)
            docker_calls = []
            build_context_files = {}

            def fake_run(argv, **kwargs):
                docker_calls.append((argv, kwargs))
                if argv[1:3] == ["image", "inspect"]:
                    return subprocess.CompletedProcess(argv, 1)
                if argv[1] == "build":
                    context_dir = Path(argv[-1])
                    for rel in files:
                        build_context_files[rel] = (context_dir / rel).read_bytes()
                    return subprocess.CompletedProcess(argv, 0)
                return subprocess.CompletedProcess(argv, 0)

            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD", "--self-test", "pytest -q"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
                patch.object(runner, "ensure_local_docker"),
                patch.object(runner, "trusted_config", return_value=(config, files)) as trusted,
                patch.object(runner, "checkout_archive", return_value=b"tar-snapshot"),
                patch.object(runner.subprocess, "run", side_effect=fake_run),
                contextlib.redirect_stdout(stdout),
            ):
                code = runner.main()

            self.assertEqual(code, 0)
            trusted.assert_called_once_with(root, "HEAD")
            self.assertEqual(build_context_files, files)
            build_calls = [argv for argv, _ in docker_calls if argv[1] == "build"]
            self.assertEqual(len(build_calls), 1)
            self.assertEqual(build_calls[0][build_calls[0].index("-t") + 1], expected_tag)

            run_calls = [(argv, kw) for argv, kw in docker_calls if argv[1] == "run"]
            rm_calls = [argv for argv, _ in docker_calls if argv[1] == "rm"]
            self.assertEqual(len(run_calls), 4)  # 3 self-test probes + 1 user command
            self.assertEqual(len(rm_calls), 4)
            for argv, kwargs in run_calls:
                self.assertEqual(argv[argv.index("--network") + 1], "none")
                self.assertIn("--read-only", argv)
                self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
                self.assertEqual(argv[argv.index("--security-opt") + 1], "no-new-privileges")
                self.assertEqual(argv[argv.index("--user") + 1], "10001:10001")
                self.assertEqual(argv[argv.index("--memory") + 1], "1g")
                tmpfs_args = [argv[i + 1] for i, flag in enumerate(argv) if flag == "--tmpfs"]
                self.assertIn(
                    f"{runner.GATE_HOME}:rw,nosuid,nodev,size=256m,uid=10001,gid=10001",
                    tmpfs_args,
                )
                self.assertIn(
                    "/work:rw,nosuid,nodev,size=512m,uid=10001,gid=10001",
                    tmpfs_args,
                )
                self.assertIn(f"export HOME={runner.GATE_HOME}", argv[argv.index("-c") + 1])
                self.assertEqual(kwargs["input"], b"tar-snapshot")
            self.assertEqual(run_calls[-1][0][-1], "pytest -q")
            out = stdout.getvalue()
            self.assertIn("Building trusted gate image", out)
            self.assertIn("Gate self-test: PASS", out)
            self.assertIn("Gate: pytest -q", out)

    def test_main_reuses_cached_image_and_honors_gate_deps_ref_env(self):
        self.addCleanup(setattr, runner, "DOCKER", runner.DOCKER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = {"dockerfile": "Dockerfile", "inputs": [], "timeout_seconds": 30}
            files = {"Dockerfile": b"FROM python:3.11-slim\n"}
            docker_calls = []

            def fake_run(argv, **kwargs):
                docker_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0)

            with (
                patch.dict(runner.os.environ, {"GATE_DEPS_REF": "origin/release"}),
                patch.object(sys, "argv", ["run_gates", "python3 -m unittest"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
                patch.object(runner, "ensure_local_docker"),
                patch.object(runner, "trusted_config", return_value=(config, files)) as trusted,
                patch.object(runner, "checkout_archive", return_value=b"snap"),
                patch.object(runner.subprocess, "run", side_effect=fake_run),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                code = runner.main()

            self.assertEqual(code, 0)
            trusted.assert_called_once_with(root, "origin/release")
            self.assertFalse(any(argv[1] == "build" for argv in docker_calls))
            self.assertEqual(sum(argv[1] == "run" for argv in docker_calls), 1)

    def test_main_error_exits_for_missing_docker_missing_checks_build_and_run_failures(self):
        self.addCleanup(setattr, runner, "DOCKER", runner.DOCKER)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = {"dockerfile": "Dockerfile", "inputs": [], "timeout_seconds": 30}
            files = {"Dockerfile": b"FROM python:3.11-slim\n"}

            # Missing docker on POSIX.
            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD", "--self-test"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value=None),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    runner.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("docker was not found on PATH", stderr.getvalue())

            # Missing docker.exe on Windows.
            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD", "--self-test"]),
                patch.object(runner.task_scope, "WINDOWS", True),
                patch.object(runner.task_scope, "git_executable", return_value="git.exe"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(
                    runner.task_scope,
                    "host_executable",
                    side_effect=FileNotFoundError("docker.exe missing"),
                ),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    runner.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("docker.exe was not found on PATH", stderr.getvalue())

            # Neither --self-test nor commands provided.
            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
                patch.object(runner, "ensure_local_docker"),
                patch.object(runner, "trusted_config", return_value=(config, files)),
                patch.object(runner, "checkout_archive", return_value=b"snap"),
                patch.object(
                    runner.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["docker"], 0),
                ),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    runner.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("Provide at least one check or --self-test", stderr.getvalue())

            # docker build fails -> exits 1 cleanly.
            def fail_build(argv, **kwargs):
                if argv[1:3] == ["image", "inspect"]:
                    return subprocess.CompletedProcess(argv, 1)
                raise subprocess.CalledProcessError(1, argv)

            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD", "--self-test"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
                patch.object(runner, "ensure_local_docker"),
                patch.object(runner, "trusted_config", return_value=(config, files)),
                patch.object(runner.subprocess, "run", side_effect=fail_build),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    runner.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("gate-sandbox:", stderr.getvalue())

            # docker run fails with non-zero exit -> exits 1 and cleans up owned container.
            cleanup_calls = []

            def fail_run(argv, **kwargs):
                if argv[1:3] == ["image", "inspect"]:
                    return subprocess.CompletedProcess(argv, 0)
                if argv[1] == "run":
                    return subprocess.CompletedProcess(argv, 2)
                if argv[1] == "rm":
                    cleanup_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0)

            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", ["run_gates", "--ref", "HEAD", "false"]),
                patch.object(runner.task_scope, "WINDOWS", False),
                patch.object(runner.task_scope, "git_executable", return_value="/usr/bin/git"),
                patch.object(runner.subprocess, "check_output", return_value=str(root) + "\n"),
                patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
                patch.object(runner, "ensure_local_docker"),
                patch.object(runner, "trusted_config", return_value=(config, files)),
                patch.object(runner, "checkout_archive", return_value=b"snap"),
                patch.object(runner.subprocess, "run", side_effect=fail_run),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    runner.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("Gate exited 2: false", stderr.getvalue())
            self.assertEqual(len(cleanup_calls), 1)

    def _init_git_repo(self, committed_files: dict[str, str | bytes]) -> tuple[Path, str]:
        """Create a real temporary Git repository with one commit and zero remote/config."""
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name).resolve()
        git_bin = runner.task_scope.git_executable()

        def run_git(*args: str) -> str:
            proc = subprocess.run(
                [git_bin, "-C", str(root), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip()

        run_git("init", "-b", "main")
        run_git("config", "user.name", "Gate Tester")
        run_git("config", "user.email", "gate@example.invalid")
        run_git("config", "commit.gpgsign", "false")
        run_git("config", "core.autocrlf", "false")
        for rel, content in committed_files.items():
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                dest.write_bytes(content)
            else:
                dest.write_text(content, encoding="utf-8", newline="\n")
        run_git("add", "-A")
        run_git("commit", "-m", "initial")
        sha = run_git("rev-parse", "HEAD")
        return root, sha

    def _run_main_in_repo(self, root: Path, argv: list[str], *, inspect_rc: int = 1):
        """Invoke runner.main() inside a real Git checkout with mocked Docker."""
        self.addCleanup(setattr, runner, "DOCKER", runner.DOCKER)
        previous_cwd = os.getcwd()
        self.addCleanup(os.chdir, previous_cwd)
        docker_calls = []
        build_context: dict[str, bytes] = {}
        real_run = subprocess.run
        real_host_exec = runner.task_scope.host_executable
        fake_docker = "docker.exe" if runner.task_scope.WINDOWS else "docker"

        def fake_host_executable(name, *args, **kwargs):
            if name == "docker":
                return fake_docker
            return real_host_exec(name, *args, **kwargs)

        def fake_docker_run(cmd, **kwargs):
            if not cmd or cmd[0] != runner.DOCKER:
                return real_run(cmd, **kwargs)
            docker_calls.append((cmd, kwargs))
            if cmd[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(cmd, inspect_rc)
            if cmd[1] == "build":
                context_dir = Path(cmd[-1])
                for file_path in sorted(context_dir.rglob("*")):
                    if file_path.is_file():
                        rel = file_path.relative_to(context_dir).as_posix()
                        build_context[rel] = file_path.read_bytes()
                return subprocess.CompletedProcess(cmd, 0)
            return subprocess.CompletedProcess(cmd, 0)

        stdout = io.StringIO()
        stderr = io.StringIO()
        os.chdir(root)
        env = {k: v for k, v in os.environ.items() if k != "GATE_DEPS_REF"}
        exit_code = 0
        with (
            patch.dict(runner.os.environ, env, clear=True),
            patch.object(sys, "argv", ["orca-agent-workflow gate", *argv]),
            patch.object(runner.task_scope, "host_executable", side_effect=fake_host_executable),
            patch.object(runner.shutil, "which", return_value="/usr/bin/docker"),
            patch.object(runner, "ensure_local_docker"),
            patch.object(runner.subprocess, "run", side_effect=fake_docker_run),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                exit_code = runner.main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return exit_code, stdout.getvalue(), stderr.getvalue(), docker_calls, build_context

    def test_standalone_gate_runs_on_plain_git_repo_without_agents_dir(self):
        root, base_sha = self._init_git_repo({"app.py": "VALUE = 1\n"})
        self.assertFalse((root / ".agents").exists())
        # Working-tree edit should be tested inside the snapshot; .env must be excluded.
        (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        (root / ".env").write_text("SECRET_TOKEN=not-for-container\n", encoding="utf-8", newline="\n")

        code, out, err, docker_calls, build_context = self._run_main_in_repo(
            root,
            [
                "--base",
                base_sha,
                "--cmd",
                "python3 -m unittest",
                "--cmd",
                "python3 -m py_compile app.py",
            ],
        )

        self.assertEqual(code, 0, err)
        self.assertEqual(set(build_context), {"Dockerfile"})
        self.assertEqual(build_context["Dockerfile"], runner.DEFAULT_DOCKERFILE.read_bytes())

        build_calls = [cmd for cmd, _ in docker_calls if cmd[1] == "build"]
        run_calls = [(cmd, kw) for cmd, kw in docker_calls if cmd[1] == "run"]
        rm_calls = [cmd for cmd, _ in docker_calls if cmd[1] == "rm"]
        self.assertEqual(len(build_calls), 1)
        self.assertEqual(len(run_calls), 2)
        self.assertEqual(len(rm_calls), 2)
        self.assertEqual(
            [cmd[-1] for cmd, _ in run_calls],
            ["python3 -m unittest", "python3 -m py_compile app.py"],
        )
        for cmd, kw in run_calls:
            self.assertEqual(cmd[cmd.index("--network") + 1], "none")
            self.assertIn("--read-only", cmd)
            self.assertEqual(cmd[cmd.index("--cap-drop") + 1], "ALL")
            self.assertEqual(cmd[cmd.index("--security-opt") + 1], "no-new-privileges")
            self.assertEqual(cmd[cmd.index("--user") + 1], "10001:10001")
            self.assertFalse(set(cmd) & {"--mount", "-v", "--volume", "-e", "--env", "--env-file"})
            with runner.tarfile.open(fileobj=io.BytesIO(kw["input"])) as archive:
                self.assertEqual(archive.getnames(), ["app.py"])
                self.assertEqual(archive.extractfile("app.py").read(), b"VALUE = 2\n")
        self.assertIn("Gate: python3 -m unittest", out)
        self.assertIn("Gate: python3 -m py_compile app.py", out)

    def test_standalone_presets_pull_committed_inputs_and_ignore_working_tree(self):
        # 1. stdlib preset ignores requirements.txt even when committed.
        root_stdlib, sha_stdlib = self._init_git_repo(
            {"requirements.txt": "pytest==8.2.0\n", "app.py": "print('ok')\n"}
        )
        config, files = runner.trusted_config(root_stdlib, sha_stdlib, preset="stdlib")
        self.assertEqual(config["dockerfile"], "Dockerfile")
        self.assertEqual(config["inputs"], [])
        self.assertEqual(set(files), {"Dockerfile"})
        self.assertEqual(files["Dockerfile"], runner.DEFAULT_DOCKERFILE.read_bytes())

        # 2. python-deps preset pulls requirements.txt (and pyproject.toml if committed) strictly from <base>.
        root_py, sha_py = self._init_git_repo(
            {"requirements.txt": "pytest==8.2.0\n", "app.py": "print('ok')\n"}
        )
        # Tamper with working tree: edit requirements.txt and add an untracked pyproject.toml.
        (root_py / "requirements.txt").write_text("evil-pkg==0.0.1\n", encoding="utf-8")
        (root_py / "pyproject.toml").write_text('[project]\nname = "untracked"\n', encoding="utf-8")

        code, _, err, _, build_context = self._run_main_in_repo(
            root_py,
            ["--base", sha_py, "--preset", "python-deps", "--cmd", "pytest -q"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(set(build_context), {"Dockerfile", "requirements.txt"})
        self.assertEqual(
            build_context["Dockerfile"],
            runner.PRESET_DOCKERFILES["python-deps"].read_bytes(),
        )
        self.assertEqual(build_context["requirements.txt"], b"pytest==8.2.0\n")
        py_dockerfile_text = build_context["Dockerfile"].decode("utf-8")
        self.assertIn(
            "python:3.11-slim-bookworm@sha256:94a8fee35252d06ab75856f15f12c7bae67b10e8a6da93c7fded82b2610926cd",
            py_dockerfile_text,
        )
        self.assertIn("10001", py_dockerfile_text)
        self.assertIn("PIP_NO_INDEX=1", py_dockerfile_text)
        self.assertIn("PYTHONSAFEPATH=1", py_dockerfile_text)
        self.assertIn("USER gate", py_dockerfile_text)
        self.assertIn("WORKDIR /work", py_dockerfile_text)

        # 3. node preset pulls package.json and package-lock.json strictly from <base>.
        committed_pkg = '{"name": "demo", "version": "1.0.0"}\n'
        committed_lock = '{"name": "demo", "lockfileVersion": 3}\n'
        root_node, sha_node = self._init_git_repo(
            {
                "package.json": committed_pkg,
                "package-lock.json": committed_lock,
                "index.js": "console.log('ok');\n",
            }
        )
        # Tamper with working tree package files.
        (root_node / "package.json").write_text('{"name": "poisoned"}\n', encoding="utf-8")
        (root_node / "package-lock.json").write_text('{"lockfileVersion": 999}\n', encoding="utf-8")

        code, _, err, _, node_context = self._run_main_in_repo(
            root_node,
            ["--base", sha_node, "--preset", "node", "--cmd", "npm test"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(set(node_context), {"Dockerfile", "package.json", "package-lock.json"})
        self.assertEqual(
            node_context["Dockerfile"],
            runner.PRESET_DOCKERFILES["node"].read_bytes(),
        )
        self.assertEqual(node_context["package.json"], committed_pkg.encode("utf-8"))
        self.assertEqual(node_context["package-lock.json"], committed_lock.encode("utf-8"))
        node_dockerfile_text = node_context["Dockerfile"].decode("utf-8")
        self.assertIn("FROM node:22-bookworm-slim", node_dockerfile_text)
        self.assertIn("10001", node_dockerfile_text)
        self.assertIn("--ignore-scripts", node_dockerfile_text)
        self.assertIn("NODE_PATH=/opt/deps/node_modules", node_dockerfile_text)
        self.assertIn("NPM_CONFIG_OFFLINE=true", node_dockerfile_text)
        self.assertIn("USER gate", node_dockerfile_text)
        self.assertIn("WORKDIR /work", node_dockerfile_text)

    def test_standalone_custom_dockerfile_and_inputs_read_strictly_from_base_commit(self):
        trusted_df = "FROM python:3.11-slim-bookworm\nUSER 10001\nWORKDIR /work\n"
        trusted_reqs = "ruff==0.6.0\n"
        root, base_sha = self._init_git_repo(
            {
                "docker/ci.Dockerfile": trusted_df,
                "deps/constraints.txt": trusted_reqs,
                "app.py": "x = 1\n",
            }
        )
        # Tamper with both files in working tree and add an untracked input file.
        (root / "docker/ci.Dockerfile").write_text("FROM untrusted:latest\n", encoding="utf-8")
        (root / "deps/constraints.txt").write_text("malicious==9.9.9\n", encoding="utf-8")
        (root / "untracked.txt").write_text("not committed\n", encoding="utf-8")

        code, _, err, docker_calls, build_context = self._run_main_in_repo(
            root,
            [
                "--base",
                base_sha,
                "--dockerfile",
                "docker/ci.Dockerfile",
                "--input",
                "deps/constraints.txt",
                "--cmd",
                "ruff check .",
            ],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(set(build_context), {"docker/ci.Dockerfile", "deps/constraints.txt"})
        self.assertEqual(build_context["docker/ci.Dockerfile"], trusted_df.encode("utf-8"))
        self.assertEqual(build_context["deps/constraints.txt"], trusted_reqs.encode("utf-8"))
        build_cmd = [cmd for cmd, _ in docker_calls if cmd[1] == "build"][0]
        self.assertTrue(
            Path(build_cmd[build_cmd.index("-f") + 1]).as_posix().endswith("docker/ci.Dockerfile")
        )

        # Combining --preset and --dockerfile is rejected.
        with self.assertRaisesRegex(ValueError, "Cannot combine --preset and --dockerfile"):
            runner.trusted_config(
                root, base_sha, preset="python-deps", dockerfile="docker/ci.Dockerfile"
            )

        # Path traversal in --dockerfile or --input is rejected.
        with self.assertRaises(ValueError):
            runner.trusted_config(root, base_sha, dockerfile="../outside.Dockerfile")
        with self.assertRaises(ValueError):
            runner.trusted_config(
                root, base_sha, dockerfile="docker/ci.Dockerfile", inputs=["../outside.txt"]
            )

        # Untracked working-tree input missing from <base> commit is rejected.
        with self.assertRaisesRegex(ValueError, "was not found at trusted ref"):
            runner.trusted_config(
                root, base_sha, dockerfile="docker/ci.Dockerfile", inputs=["untracked.txt"]
            )

    def test_standalone_missing_commands_and_missing_origin_head_give_clear_errors(self):
        root, base_sha = self._init_git_repo({"app.py": "print('ok')\n"})

        # Standalone repo with no .agents/workflow.json and no --cmd / --self-test.
        code, _, err, docker_calls, _ = self._run_main_in_repo(root, ["--base", base_sha])
        self.assertEqual(code, 1)
        self.assertIn("Provide at least one check or --self-test", err)
        self.assertIn("--cmd", err)
        self.assertEqual(docker_calls, [])

        # Standalone repo with no origin/HEAD and no --base / --ref.
        code, _, err, docker_calls, _ = self._run_main_in_repo(root, ["--cmd", "python3 -V"])
        self.assertEqual(code, 1)
        self.assertIn("--ref", err)
        self.assertIn("--base main", err)
        self.assertIn("--base HEAD", err)
        self.assertEqual(docker_calls, [])

        # Unresolvable --base ref gives a clear error.
        code, _, err, docker_calls, _ = self._run_main_in_repo(
            root, ["--base", "does-not-exist", "--cmd", "python3 -V"]
        )
        self.assertEqual(code, 1)
        self.assertIn("Could not resolve trusted ref", err)
        self.assertEqual(docker_calls, [])

    def test_configured_repo_runs_project_checks_and_allows_cmd_and_preset_overrides(self):
        workflow = committed(
            {"dockerfile": None, "inputs": [], "memory": "1g", "timeout_seconds": 120},
            project={
                "name": "Configured",
                "repository": "example/configured",
                "checks": ["python3 -m unittest discover -s tests"],
            },
        )
        root, base_sha = self._init_git_repo(
            {
                ".agents/workflow.json": workflow,
                "requirements.txt": "pytest==8.3.0\n",
                "app.py": "x = 1\n",
            }
        )

        # Without --cmd, configured project.checks are executed.
        code, _, err, docker_calls, build_context = self._run_main_in_repo(
            root, ["--base", base_sha]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(set(build_context), {"Dockerfile"})
        run_calls = [cmd for cmd, _ in docker_calls if cmd[1] == "run"]
        self.assertEqual([cmd[-1] for cmd in run_calls], ["python3 -m unittest discover -s tests"])
        self.assertEqual(run_calls[0][run_calls[0].index("--memory") + 1], "1g")

        # Explicit --cmd overrides project.checks, and --preset overrides the image while keeping limits.
        code, _, err, docker_calls, build_context = self._run_main_in_repo(
            root,
            ["--base", base_sha, "--preset", "python-deps", "--cmd", "pytest -k smoke"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(set(build_context), {"Dockerfile", "requirements.txt"})
        self.assertEqual(
            build_context["Dockerfile"],
            runner.PRESET_DOCKERFILES["python-deps"].read_bytes(),
        )
        run_calls = [cmd for cmd, _ in docker_calls if cmd[1] == "run"]
        self.assertEqual([cmd[-1] for cmd in run_calls], ["pytest -k smoke"])
        self.assertEqual(run_calls[0][run_calls[0].index("--memory") + 1], "1g")


if __name__ == "__main__":
    unittest.main()
