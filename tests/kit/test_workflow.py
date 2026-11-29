"""Test init/start through user commands; no model calls or Orca server."""

import base64
import importlib.util
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

try:
    import pty
except ImportError:  # Windows: no pseudo-terminal module
    pty = None

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src")

# Minimal C# 5 trampoline compiled once per Python interpreter on Windows using
# the OS-bundled .NET Framework csc.exe so tests never depend on private
# pip._vendor.distlib internals. Each <name>.exe delegates directly to its
# sibling <name>.py via CreateProcessW (UseShellExecute = false, no cmd.exe).
_WINDOWS_TRAMPOLINE_CS = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Text;

internal static class Program
{
    private static string Quote(string arg)
    {
        if (arg.Length == 0)
        {
            return "\"\"";
        }
        bool needsQuotes = false;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '"')
            {
                needsQuotes = true;
                break;
            }
        }
        if (!needsQuotes)
        {
            return arg;
        }
        StringBuilder sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0)
                {
                    sb.Append('\\', backslashes);
                    backslashes = 0;
                }
                sb.Append(c);
            }
        }
        if (backslashes > 0)
        {
            sb.Append('\\', backslashes * 2);
        }
        sb.Append('"');
        return sb.ToString();
    }

    public static int Main(string[] args)
    {
        string pythonExe = Encoding.UTF8.GetString(Convert.FromBase64String("__PYTHON_B64__"));
        string scriptPath = Path.ChangeExtension(typeof(Program).Assembly.Location, ".py");
        string[] allArgs = new string[args.Length + 1];
        allArgs[0] = Quote(scriptPath);
        for (int i = 0; i < args.Length; i++)
        {
            allArgs[i + 1] = Quote(args[i]);
        }
        ProcessStartInfo psi = new ProcessStartInfo();
        psi.FileName = pythonExe;
        psi.Arguments = string.Join(" ", allArgs);
        psi.UseShellExecute = false;
        using (Process proc = Process.Start(psi))
        {
            proc.WaitForExit();
            return proc.ExitCode;
        }
    }
}
"""

_WINDOWS_TRAMPOLINE_CACHE: dict[str, bytes | None] = {}


def _find_windows_csc() -> str | None:
    """Locate Windows' built-in .NET Framework C# compiler without third-party packages."""
    windir = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    for subdir in ("Framework64", "Framework"):
        candidate = Path(windir) / "Microsoft.NET" / subdir / "v4.0.30319" / "csc.exe"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("csc")


def _windows_trampoline_bytes(python_exe: str) -> bytes | None:
    """Compile and cache a native Windows .exe trampoline for python_exe, or return None."""
    if python_exe in _WINDOWS_TRAMPOLINE_CACHE:
        return _WINDOWS_TRAMPOLINE_CACHE[python_exe]
    csc = _find_windows_csc()
    if not csc:
        _WINDOWS_TRAMPOLINE_CACHE[python_exe] = None
        return None
    b64 = base64.b64encode(python_exe.encode("utf-8")).decode("ascii")
    source = _WINDOWS_TRAMPOLINE_CS.replace("__PYTHON_B64__", b64)
    with tempfile.TemporaryDirectory(prefix="orca-win-trampoline-") as directory:
        temp = Path(directory)
        cs_path = temp / "trampoline.cs"
        exe_path = temp / "trampoline.exe"
        cs_path.write_text(source, encoding="utf-8")
        try:
            result = subprocess.run(
                [csc, "/nologo", "/optimize+", "/target:exe", f"/out:{exe_path}", str(cs_path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            _WINDOWS_TRAMPOLINE_CACHE[python_exe] = None
            return None
        data = exe_path.read_bytes() if result.returncode == 0 and exe_path.is_file() else None
    _WINDOWS_TRAMPOLINE_CACHE[python_exe] = data
    return data


def _public_distlib_launcher() -> bytes | None:
    """Optional fallback using the public standalone distlib package (never pip._vendor)."""
    try:
        import distlib  # type: ignore[import-not-found]
    except ImportError:
        return None
    machine = platform.machine().lower()
    if "arm" in machine or "aarch64" in machine:
        candidates = ("t64-arm.exe", "t64.exe")
    elif sys.maxsize > 2**32:
        candidates = ("t64.exe", "t32.exe")
    else:
        candidates = ("t32.exe", "t64.exe")
    folder = Path(distlib.__file__).parent
    for name in candidates:
        launcher = folder / name
        if launcher.is_file():
            return launcher.read_bytes()
    return None


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.base = Path(self.folder.name).resolve()
        self.target = self.base / "my-app"
        self.tools = self.base / "bin"
        self.tools.mkdir()
        self._windows_cli_unavailable: str | None = None
        self.log = self.base / "calls.jsonl"
        self.env = dict(
            os.environ,
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONSAFEPATH="1",
            PATH=str(self.tools) + os.pathsep + os.environ["PATH"],
            WORKFLOW_TEST_LOG=str(self.log),
            # The installed launcher runs the kit's source instead of fetching a release.
            ORCA_AGENT_WORKFLOW_RUNTIME=RUNTIME,
            PYTHONPATH=RUNTIME,
        )
        for name in ("claude", "codex"):
            self.fake_command(name, "import sys\nsys.exit(99)\n")
        self.fake_command("orca", r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["WORKFLOW_TEST_LOG"]).open("a") as log:
    log.write(json.dumps(args) + "\n")
mode = os.environ.get("WORKFLOW_TEST_MODE", "registered")
if args[:2] == ["repo", "show"]:
    if mode == "repo-show-non-json":
        print("orca daemon unavailable", file=sys.stderr)
        sys.exit(1)
    if mode == "transport":
        print(json.dumps({"ok": False, "error": {"code": "runtime_access_denied"}}))
        sys.exit(1)
    if mode in ("unregistered", "registration-failed", "repo-add-non-json"):
        print(json.dumps({"ok": False, "error": {"code": "repo_not_found"}}))
        sys.exit(1)
if args[:2] == ["repo", "add"] and mode == "registration-failed":
    print(json.dumps({"ok": False, "error": {"code": "refused"}}))
    sys.exit(1)
if args[:2] == ["repo", "add"] and mode == "repo-add-non-json":
    print("plain text add failure")
    print("permission denied", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["worktree", "create"]:
    if mode == "launch-failed":
        print(json.dumps({"ok": False, "error": {"operationId": "synthetic-retry-id"}}))
        sys.exit(1)
    if mode == "launch-unknown":
        print("reply interrupted")
        sys.exit(1)
    prompt_outcome = "unknown" if mode == "launch-incomplete" else "journaled"
    workspace = {} if mode == "launch-missing-workspace" else {"path": "/fixture/first-task-2"}
    print(json.dumps({"ok": True, "result": {
        "worktree": workspace,
        "launch": {"outcome": {"kind": "structured", "handle": "synthetic-agent"},
                   "prompt": {"outcome": prompt_outcome}},
    }}))
else:
    print(json.dumps({"ok": True, "result": {"fixture": True}}))
""")

    def fake_command(self, name, source):
        """A fake CLI on PATH: a shebang script on POSIX; on Windows a native .exe
        trampoline compiled once via Windows' built-in .NET Framework csc.exe (falling
        back to standalone public distlib if installed), because workflow.py refuses
        batch launchers and tests must not rely on private pip._vendor internals."""
        if os.name != "nt":
            path = self.tools / name
            path.write_text("#!" + sys.executable + "\n" + source, encoding="utf-8")
            path.chmod(0o755)
            return
        trampoline = _windows_trampoline_bytes(sys.executable)
        if trampoline is not None:
            (self.tools / f"{name}.py").write_text(source, encoding="utf-8")
            (self.tools / f"{name}.exe").write_bytes(trampoline)
            return
        launcher = _public_distlib_launcher()
        if launcher is not None:
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w") as archive:
                archive.writestr("__main__.py", source)
            shebang = f'#!"{sys.executable}"\r\n'.encode()
            (self.tools / f"{name}.exe").write_bytes(launcher + shebang + payload.getvalue())
            return
        # Keep non-executing readiness/dry-run tests running; tests that actually invoke
        # fake CLIs skip cleanly in require_executable_fixtures().
        (self.tools / f"{name}.exe").write_bytes(b"")
        self._windows_cli_unavailable = (
            "Building fake Windows .exe CLIs requires .NET Framework csc.exe or standalone distlib"
        )

    def command(self, script, *args):
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=self.base,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def init(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "init", "--target", str(self.target),
             "--coordinator", "codex", *args],
            cwd=self.base,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def setup_project(self, *args):
        return self.init("--apply", *args)

    def config(self):
        return json.loads((self.target / ".agents/workflow.json").read_text())

    def app(self, *args):
        return self.command(self.target / ".agents/workflow.py", *args)

    def commit(self):
        for args in (
            ["init", "-q"],
            ["add", "."],
            [
                "-c",
                "user.name=Example",
                "-c",
                "user.email=example@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "synthetic app",
            ],
        ):
            subprocess.run(["git", "-C", str(self.target), *args], check=True, capture_output=True)

    def require_executable_fixtures(self):
        if os.name == "nt" and self._windows_cli_unavailable:
            self.skipTest(self._windows_cli_unavailable)
        if os.name != "nt" and not os.access(self.tools / "orca", os.X_OK):
            self.skipTest("Temporary mount is noexec; fake CLI launch coverage runs on host/CI.")

    def calls(self):
        return (
            [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        )

    def test_preview_is_write_free_and_does_not_require_github(self):
        result = self.init("--stack", "node")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Nothing written", result.stdout)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.calls(), [])

    def test_optional_files_are_installed_only_on_request(self):
        self.assertEqual(self.setup_project().returncode, 0)
        self.assertFalse((self.target / ".opencode").exists())
        self.assertFalse((self.target / ".githooks").exists())
        result = self.setup_project("--opencode", "--pre-push-hook")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.target / ".opencode/commands/start-task.md").is_file())
        self.assertTrue((self.target / ".githooks/pre-push").is_file())

    def test_adoption_revisions_before_commit_on_branch_and_after_integration(self):
        self.target.mkdir()
        (self.target / "README.md").write_text("Existing app")
        self.commit()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.target), *args], text=True
            ).strip()

        initial = git("rev-parse", "HEAD")
        no_default = json.loads(self.init().stdout)["current_revisions"]
        self.assertEqual(no_default["gate (origin default branch)"], "origin/HEAD unavailable")
        self.assertEqual(no_default["worker (merge base with origin/HEAD)"], "origin/HEAD unavailable")
        git("update-ref", "refs/remotes/origin/main", initial)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("switch", "-qc", "adoption")
        preview = json.loads(self.init().stdout)["current_revisions"]
        self.assertEqual(set(preview.values()), {f"{initial} (policy unavailable)"})
        self.assertEqual(self.setup_project().returncode, 0)
        uncommitted = self.app("status")
        self.assertNotEqual(uncommitted.returncode, 0)
        self.assertIn(f"{initial} (policy unavailable)", uncommitted.stdout)

        self.commit()
        adopted = git("rev-parse", "HEAD")
        branch = self.app("status")
        self.assertIn(f"workspace (committed HEAD): {adopted} (policy present)", branch.stdout)
        self.assertIn(f"gate (origin default branch): {initial} (policy unavailable)", branch.stdout)
        self.assertIn(f"worker (merge base with origin/HEAD): {initial} (policy unavailable)", branch.stdout)
        git("update-ref", "refs/remotes/origin/main", adopted)
        integrated = self.app("status")
        self.assertEqual(integrated.stdout.count(f"{adopted} (policy present)"), 3)

    def test_detects_node_checks_preserves_application_and_never_runs_checks(self):
        self.target.mkdir()
        (self.target / "package.json").write_text(
            json.dumps(
                {
                    "packageManager": "pnpm@10.0.0",
                    "scripts": {"test": "touch model-was-called", "check": "tsc --noEmit"},
                }
            )
        )
        (self.target / "README.md").write_text("My application\n")
        result = self.setup_project()
        self.assertEqual(result.returncode, 0, result.stderr)
        project = self.config()["project"]
        self.assertEqual(project["stack"], "node")
        self.assertEqual(project["checks"], ["pnpm run check", "pnpm run test"])
        self.assertEqual(project["repository"], "local/my-app")
        self.assertEqual(project["coordinator"]["agent"], "codex")
        self.assertEqual((self.target / "README.md").read_text(), "My application\n")
        self.assertFalse((self.target / "model-was-called").exists())
        self.assertFalse((self.target / ".git").exists())
        self.assertIsNone(self.config()["gates"]["dockerfile"])  # the standard-library image
        policy = self.config()
        self.assertFalse(policy["roles"]["implementer"][1]["enabled"])
        self.assertFalse(policy["roles"]["reviewer"][1]["enabled"])
        self.assertEqual(self.calls(), [])

    def test_setup_detects_origin_and_is_idempotent(self):
        self.target.mkdir()
        subprocess.run(["git", "init", "-q", str(self.target)], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.target),
                "remote",
                "add",
                "origin",
                "git@github.com:example/my-app.git",
            ],
            check=True,
        )
        result = self.setup_project(
            "--stack", "python", "--check", "python3 -m unittest discover -s tests"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.config()["project"]["repository"],
            "example/my-app",
        )
        result = self.setup_project()
        self.assertEqual(result.returncode, 0, result.stderr)
        actions = {f["action"] for f in json.loads(result.stdout)["files"]}
        self.assertEqual(actions, {"unchanged"})

    def test_custom_instructions_are_kept_with_a_candidate_to_merge(self):
        self.target.mkdir()
        (self.target / "AGENTS.md").write_text("Custom rules")
        result = self.setup_project()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["requires_merge"], ["AGENTS.md"])
        self.assertEqual((self.target / "AGENTS.md").read_text(), "Custom rules")
        candidate = self.target / ".tmp/orca-agent-workflow/merge/AGENTS.md"
        self.assertIn("start-task", candidate.read_text())
        self.assertEqual(self.calls(), [])

    def interactive(self, responses, *args, script):
        if pty is None:
            self.skipTest("Interactive prompts need a POSIX pseudo-terminal to drive")
        master, slave = pty.openpty()
        try:
            with subprocess.Popen(
                [sys.executable, str(script), *args],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self.env,
            ) as process:
                os.write(master, responses)
                try:
                    output, errors = process.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    output, errors = process.communicate()
                    self.fail("Interactive command timed out: " + output + errors)
                return process.returncode, output, errors
        finally:
            os.close(master)
            os.close(slave)

    def test_start_without_a_task_asks_for_one_and_opens_coordinator(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        code, output, errors = self.interactive(
            b"Build a small feature\n", "start", script=self.target / ".agents/workflow.py"
        )
        self.assertEqual(code, 0, errors)
        self.assertIn("What would you like", output)
        self.assertIn("Continue in Orca", output)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"], ["worktree", "create"]])

    def test_adoption_handoff_waits_for_first_task_and_identifies_session(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        blocked = self.app("start", "--wait-for-task")
        self.assertNotEqual(blocked.returncode, 0)
        self.commit()
        conflict = self.app("start", "--wait-for-task", "An existing task")
        self.assertNotEqual(conflict.returncode, 0)
        preview = self.app("start", "--wait-for-task", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        command = json.loads(preview.stdout)["command"]
        self.assertIn("ask the user for their first task and wait", command[command.index("--prompt") + 1])
        self.assertEqual(self.calls(), [])
        result = self.app("start", "--wait-for-task")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Orca workspace: /fixture/first-task-2", result.stdout)
        self.assertIn("Session: synthetic-agent", result.stdout)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"], ["worktree", "create"]])

    def test_generated_entrypoint_works_without_starter_and_helps_uncommitted_user(self):
        self.assertEqual(self.setup_project().returncode, 0)
        self.assertFalse((self.target / "scripts").exists())
        result = self.app("start", "Build a small feature", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertFalse(plan["ready_for_planning"])
        self.assertEqual(plan["model_calls"], 0)
        self.assertIn("commit", " ".join(plan["before_starting"]))
        self.assertEqual(self.calls(), [])
        result = self.app("start", "Build a feature")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_dry_run_and_real_launch_use_committed_base_and_safe_arguments(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        task = "Build a page; $(touch should-not-exist)"
        result = self.app("start", task, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertTrue(plan["ready_for_planning"])
        self.assertEqual(self.calls(), [])
        result = self.app("start", task)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"], ["worktree", "create"]])
        command = self.calls()[-1]
        self.assertEqual(
            command[command.index("--base-branch") + 1],
            subprocess.check_output(
                ["git", "-C", str(self.target), "rev-parse", "HEAD"], text=True
            ).strip(),
        )
        self.assertEqual(command[command.index("--setup") + 1], "skip")
        self.assertEqual(command[command.index("--agent") + 1], "codex")
        prompt = command[command.index("--prompt") + 1]
        self.assertIn(task, prompt)
        self.assertIn("Use start-task", prompt)
        self.assertIn("\n\nUser goal:\n", prompt)
        self.assertNotIn("\\n", prompt)
        self.assertIn("explicit user approval", prompt)
        self.assertIn("before any implementation worker dispatch", prompt)
        self.assertIn("--no-parent", command)
        self.assertFalse((self.base / "should-not-exist").exists())

    def test_linked_worktree_uses_main_repo_path_and_its_own_commit(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        linked = self.base / "linked checkout"
        subprocess.run(["git", "-C", str(self.target), "worktree", "add", "--detach", str(linked)],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(linked), "-c", "user.name=Example",
                        "-c", "user.email=example@example.invalid", "-c", "core.hooksPath=/dev/null",
                        "commit", "--allow-empty", "-qm", "linked worktree only"],
                       check=True, capture_output=True)
        head = subprocess.check_output(["git", "-C", str(linked), "rev-parse", "HEAD"], text=True).strip()
        launcher = linked / ".agents/workflow.py"
        preview = self.command(launcher, "start", "--wait-for-task", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(self.calls(), [])
        plan = json.loads(preview.stdout)
        self.assertTrue(plan["ready_for_planning"], plan["before_starting"])
        command = plan["command"]
        self.assertEqual(command[command.index("--repo") + 1], f"path:{self.target}")
        self.assertEqual(command[command.index("--base-branch") + 1], head)

        self.env["WORKFLOW_TEST_MODE"] = "unregistered"
        launch = self.command(launcher, "start", "--wait-for-task")
        self.assertEqual(launch.returncode, 0, launch.stderr)
        self.assertEqual(self.calls(), [
            ["repo", "show", "--repo", f"path:{self.target}", "--json"],
            ["repo", "add", "--path", str(self.target), "--json"],
            command[1:],
        ])

    def test_start_registers_missing_project_once(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        self.env["WORKFLOW_TEST_MODE"] = "unregistered"
        result = self.app("start", "Add a feature")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [x[:2] for x in self.calls()],
            [["repo", "show"], ["repo", "add"], ["worktree", "create"]],
        )

    def test_unencodable_task_text_does_not_fail_a_finished_launch(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        self.env["PYTHONIOENCODING"] = "ascii"
        result = self.app("start", "Übersetze die Startseite — 日本語")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"], ["worktree", "create"]])

    @unittest.skipUnless(os.name == "nt", "Batch launchers exist only on Windows")
    def test_batch_orca_launcher_is_refused_before_any_call(self):
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        batch = self.base / "batch-bin"
        batch.mkdir()
        (batch / "orca.cmd").write_text(
            f'@"{sys.executable}" -c "open(r\'{self.log}\', \'a\').write(\'ran\\n\')"\r\n',
            encoding="utf-8",
        )
        self.env["PATH"] = str(batch) + os.pathsep + self.env["PATH"]
        result = self.app("start", "Add a feature & echo injected")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("batch launcher", result.stderr)
        self.assertFalse(self.log.exists())

    def test_dirty_project_or_disabled_coordinator_cannot_start(self):
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        (self.target / "scratch.txt").write_text("Work in progress")
        result = self.app("start", "Add a feature")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])
        (self.target / "scratch.txt").unlink()
        path = self.target / ".agents/workflow.json"
        policy = json.loads(path.read_text())
        for profile in policy["roles"]["planner"]:
            profile["enabled"] = False
        path.write_text(json.dumps(policy))
        self.commit()
        result = self.app("start", "Add a feature")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enabled exact coordinator", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_transport_registration_and_launch_failures_never_retry(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        for mode, expected in (
            ("transport", [["repo", "show"]]),
            ("registration-failed", [["repo", "show"], ["repo", "add"]]),
            ("launch-failed", [["repo", "show"], ["worktree", "create"]]),
            ("launch-unknown", [["repo", "show"], ["worktree", "create"]]),
            ("launch-incomplete", [["repo", "show"], ["worktree", "create"]]),
            ("launch-missing-workspace", [["repo", "show"], ["worktree", "create"]]),
        ):
            with self.subTest(mode=mode):
                if self.log.exists():
                    self.log.unlink()
                self.env["WORKFLOW_TEST_MODE"] = mode
                result = self.app("start", "Add a feature")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual([x[:2] for x in self.calls()], expected)
                if mode.startswith("launch"):
                    self.assertIn("do not retry as a fresh launch", result.stderr)
                if mode == "launch-failed":
                    self.assertIn("synthetic-retry-id", result.stdout)

    # Antigravity (Gemini 4 Neon) is an opt-in planner; it is never a coordinator.

    NEON = "gemini-4-neon-high"

    def neon_profile(self):
        return {"agent": "antigravity", "model": self.NEON, "enabled": True}

    def rewrite_config(self, change):
        path = self.target / ".agents/workflow.json"
        policy = json.loads(path.read_text())
        change(policy)
        path.write_text(json.dumps(policy, indent=2) + "\n")

    def test_explicit_antigravity_coordinator_is_rejected_with_a_message(self):
        self.assertEqual(self.setup_project("--antigravity-planner", self.NEON).returncode, 0)

        def select(policy):
            policy["project"]["coordinator"] = {"agent": "antigravity", "model": self.NEON}

        self.rewrite_config(select)
        self.commit()
        for arguments in (("start", "Add a feature", "--dry-run"), ("start", "Add a feature"), ("status",)):
            with self.subTest(arguments=arguments):
                result = self.app(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("antigravity", result.stderr.lower())
                self.assertIn("coordinator", result.stderr.lower())
        self.assertEqual(self.calls(), [])

    def test_omitted_coordinator_skips_a_leading_neon_planner(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project("--antigravity-planner", self.NEON).returncode, 0)

        def neon_first(policy):
            del policy["project"]["coordinator"]
            planners = policy["roles"]["planner"]
            planners.insert(0, planners.pop())  # Neon first, then Claude and Codex

        self.rewrite_config(neon_first)
        self.assertEqual(self.config()["roles"]["planner"][0]["agent"], "antigravity")
        self.commit()
        result = self.app("start", "Add a feature", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertTrue(plan["ready_for_planning"], plan["before_starting"])
        command = plan["command"]
        self.assertEqual(command[command.index("--agent") + 1], "claude")
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-5")
        self.assertNotIn("antigravity", command)
        self.assertEqual(self.calls(), [])
        status = self.app("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("Coordinator: claude / claude-opus-5-5", status.stdout)

    def test_neon_only_planner_reports_how_to_add_a_coordinator(self):
        self.assertEqual(self.setup_project("--antigravity-planner", self.NEON).returncode, 0)

        def only_neon(policy):
            del policy["project"]["coordinator"]
            policy["roles"]["planner"] = [self.neon_profile()]

        self.rewrite_config(only_neon)
        self.commit()
        for arguments in (("start", "Add a feature", "--dry-run"), ("start", "Add a feature"), ("status",)):
            with self.subTest(arguments=arguments):
                result = self.app(*arguments)
                self.assertNotEqual(result.returncode, 0)
                message = result.stderr.lower()
                self.assertIn("coordinator", message)
                self.assertIn("claude", message)
                self.assertIn("codex", message)
                self.assertIn("workflow.json", message)
        self.assertEqual(self.calls(), [])

    def _load_workflow_launcher(self, script_path):
        spec = importlib.util.spec_from_file_location("workflow_launcher_test", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_find_uvx_requires_executable_bit_on_posix_and_ignores_checkout(self):
        self.assertEqual(self.setup_project().returncode, 0)
        launcher = self._load_workflow_launcher(self.target / ".agents/workflow.py")
        if os.name == "nt":
            self.skipTest("Executable bit check is POSIX-only")
        nonexec_dir = self.base / "nonexec-bin"
        exec_dir = self.base / "exec-bin"
        planted_dir = self.target / "bin"
        for folder in (nonexec_dir, exec_dir, planted_dir):
            folder.mkdir(parents=True, exist_ok=True)
        nonexec_uvx = nonexec_dir / "uvx"
        nonexec_uvx.write_text("#!/bin/sh\n")
        nonexec_uvx.chmod(0o644)
        planted_uvx = planted_dir / "uvx"
        planted_uvx.write_text("#!/bin/sh\n")
        planted_uvx.chmod(0o755)
        real_uvx = exec_dir / "uvx"
        real_uvx.write_text("#!/bin/sh\n")
        real_uvx.chmod(0o755)
        access_cm = (
            patch.object(os, "access", side_effect=lambda p, m: bool(os.stat(p).st_mode & 0o111))
            if not os.access(real_uvx, os.X_OK)
            else patch.object(os, "access", wraps=os.access)
        )
        with (
            patch.dict(
                os.environ,
                {"PATH": os.pathsep.join(["", ".", str(planted_dir), str(nonexec_dir), str(exec_dir)])},
            ),
            access_cm,
        ):
            self.assertEqual(launcher.find_uvx(), str(real_uvx.resolve()))
        with (
            patch.dict(
                os.environ,
                {"PATH": os.pathsep.join(["", ".", str(planted_dir), str(nonexec_dir)])},
            ),
            access_cm,
        ):
            self.assertIsNone(launcher.find_uvx())

    def test_workflow_launcher_preserves_relative_path_args_from_subdirectory(self):
        self.assertEqual(self.setup_project().returncode, 0)
        (self.target / "app.txt").write_text("hello\n")
        self.commit()
        head = subprocess.check_output(
            ["git", "-C", str(self.target), "rev-parse", "HEAD"], text=True
        ).strip()
        manifest_data = {
            "version": 3,
            "root": str(self.target.resolve()),
            "head": head,
            "role": "implementer",
            "approval_reference": "subdir-relative-path-test",
            "expires_at": time.time() + 1800,
            "read": ["app.txt"],
            "write": [],
            "sensitive": [],
            "commands": {},
            "runtime_read": [],
            "infrastructure": [],
            "policy_base": head,
            "sensitive_extra": [],
        }
        sub = self.target / "nested" / "sub"
        sub.mkdir(parents=True)
        (sub / "local-manifest.json").write_text(json.dumps(manifest_data))
        for flag_args in (
            ("scope", "validate", "--manifest", "local-manifest.json"),
            ("scope", "validate", "--manifest=./local-manifest.json"),
        ):
            with self.subTest(args=flag_args):
                result = subprocess.run(
                    [sys.executable, str(self.target / ".agents/workflow.py"), *flag_args],
                    cwd=sub,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["valid"])
        # Also works when invoked from outside ROOT with a caller-relative manifest path.
        (self.base / "outside-manifest.json").write_text(json.dumps(manifest_data))
        outside_result = subprocess.run(
            [
                sys.executable,
                str(self.target / ".agents/workflow.py"),
                "scope",
                "validate",
                "--manifest",
                "./outside-manifest.json",
            ],
            cwd=self.base,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(outside_result.returncode, 0, outside_result.stderr)
        self.assertTrue(json.loads(outside_result.stdout)["valid"])
        # Checkout-relative flags like `plan --spec` stay untouched.
        launcher = self._load_workflow_launcher(self.target / ".agents/workflow.py")
        self.assertEqual(
            launcher.resolve_path_args(["plan", "--spec", "specs/demo.md", "--role", "implementer"], sub),
            ["plan", "--spec", "specs/demo.md", "--role", "implementer"],
        )

    def test_start_resolved_and_install_reject_batch_and_avoid_cwd_shadowing(self):
        sys.path.insert(0, RUNTIME)
        from orca_agent_workflow import executables, install, start

        batch_dir = self.base / "win-batch"
        batch_dir.mkdir()
        (batch_dir / "orca.cmd").write_text("@echo off\r\n")
        decoy_cwd = self.base / "decoy-cwd"
        decoy_cwd.mkdir()
        (decoy_cwd / "orca.exe").write_bytes(b"decoy")
        native_dir = self.base / "win-native"
        native_dir.mkdir()
        (native_dir / "orca.exe").write_bytes(b"native")
        old_cwd = Path.cwd()
        os.chdir(decoy_cwd)
        self.addCleanup(os.chdir, old_cwd)
        with (
            patch.object(executables, "WINDOWS", True),
            patch.dict(os.environ, {"PATH": os.pathsep.join([str(batch_dir), str(native_dir)])}),
        ):
            with self.assertRaisesRegex(ValueError, "batch launcher"):
                start.resolved(["orca", "status"], self.target)
        for bad in (r"C:\Orca\orca.cmd.", r"C:\Orca\orca.bat "):
            with patch.object(executables, "WINDOWS", True):
                with self.assertRaisesRegex(ValueError, "batch launcher"):
                    start.resolved([bad, "status"], self.target)
        # CWD decoy is ignored when PATH only lists relative/empty entries ahead of native_dir.
        with (
            patch.object(executables, "WINDOWS", True),
            patch.dict(os.environ, {"PATH": os.pathsep.join(["", ".", str(native_dir)])}),
        ):
            self.assertEqual(
                start.resolved(["orca", "status"], self.target),
                [str(native_dir / "orca.exe"), "status"],
            )
        # install.origin_repository uses executables.git_executable rather than bare "git".
        self.target.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.target)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.target), "remote", "add", "origin", "https://github.com/example/demo.git"],
            check=True,
        )
        with patch.object(
            executables, "git_executable", wraps=executables.git_executable
        ) as git_lookup:
            self.assertEqual(install.origin_repository(self.target), "example/demo")
            git_lookup.assert_called_once_with(self.target)

    def test_start_handles_non_json_repo_show_and_add_errors(self):
        self.require_executable_fixtures()
        self.assertEqual(self.setup_project().returncode, 0)
        self.commit()
        self.env["WORKFLOW_TEST_MODE"] = "repo-show-non-json"
        show_result = self.app("start", "Add a feature")
        self.assertNotEqual(show_result.returncode, 0)
        self.assertIn("Orca could not inspect this project.", show_result.stderr)
        self.assertIn("orca daemon unavailable", show_result.stderr)
        self.assertNotIn("JSONDecodeError", show_result.stderr)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"]])
        self.log.unlink()
        self.env["WORKFLOW_TEST_MODE"] = "repo-add-non-json"
        add_result = self.app("start", "Add a feature")
        self.assertNotEqual(add_result.returncode, 0)
        self.assertIn("Orca registration failed.", add_result.stderr)
        self.assertIn("plain text add failure", add_result.stderr)
        self.assertIn("permission denied", add_result.stderr)
        self.assertNotIn("JSONDecodeError", add_result.stderr)
        self.assertEqual([x[:2] for x in self.calls()], [["repo", "show"], ["repo", "add"]])

    def test_doctor_handles_missing_and_malformed_workflow_json(self):
        empty = self.base / "no-config"
        empty.mkdir()
        result = subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", "doctor"],
            cwd=empty,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        record = json.loads(result.stdout)
        self.assertFalse(record["contract_valid"])
        self.assertFalse(record["project_checks_configured"])
        self.assertTrue(record["problems"])
        # Malformed workflow.json directly via doctor.main() also returns clean JSON and exit 1.
        sys.path.insert(0, RUNTIME)
        from orca_agent_workflow import doctor

        (empty / ".agents").mkdir()
        (empty / ".agents/workflow.json").write_text("{broken-json", encoding="utf-8")
        stdout = io.StringIO()
        with (
            patch.object(doctor.task_scope, "project_folder", return_value=empty),
            patch.object(sys, "stdout", stdout),
        ):
            code = doctor.main()
        self.assertEqual(code, 1)
        malformed = json.loads(stdout.getvalue())
        self.assertFalse(malformed["contract_valid"])
        self.assertTrue(malformed["problems"])

    def test_check_sync_handles_non_dict_roles_missing_contract_docs_and_blank_checks(self):
        sys.path.insert(0, RUNTIME)
        from orca_agent_workflow import check_sync

        self.assertEqual(self.setup_project().returncode, 0)
        config_path = self.target / ".agents/workflow.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["project"]["checks"] = ["   ", ""]
        config["roles"]["planner"] = ["not-a-dict", *config["roles"]["planner"]]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        (self.target / "AGENTS.md").unlink()
        (self.target / "CLAUDE.md").unlink()
        (self.target / ".agents/WORKFLOW.md").unlink()
        problems = check_sync.check(self.target)
        joined = "\n".join(problems)
        self.assertIn("project.checks must be a list of non-empty commands", joined)
        self.assertIn("Invalid planner profile", joined)
        self.assertIn("Missing workflow file: AGENTS.md", joined)
        self.assertIn("Missing workflow file: CLAUDE.md", joined)
        self.assertIn("Missing workflow file: .agents/WORKFLOW.md", joined)

    def test_windows_fake_command_strategy_uses_trampoline_and_clean_fallbacks(self):
        # 1. Primary strategy: csc.exe trampoline writes sibling .py and .exe without pip internals.
        with (
            patch.object(os, "name", "nt"),
            patch(f"{__name__}._windows_trampoline_bytes", return_value=b"MZ-trampoline"),
        ):
            self.fake_command("demo_trampoline", "print('ok')\n")
        self.assertEqual((self.tools / "demo_trampoline.exe").read_bytes(), b"MZ-trampoline")
        self.assertEqual(
            (self.tools / "demo_trampoline.py").read_text(encoding="utf-8"), "print('ok')\n"
        )
        self.assertIsNone(self._windows_cli_unavailable)

        # 2. Secondary fallback: standalone public distlib launcher + zipped __main__.py.
        with (
            patch.object(os, "name", "nt"),
            patch(f"{__name__}._windows_trampoline_bytes", return_value=None),
            patch(f"{__name__}._public_distlib_launcher", return_value=b"MZ-distlib"),
        ):
            self.fake_command("demo_distlib", "print('from-distlib')\n")
        raw = (self.tools / "demo_distlib.exe").read_bytes()
        self.assertTrue(raw.startswith(b"MZ-distlib#!"))
        self.assertIn(b"__main__.py", raw)

        # 3. Clean fallback when neither csc.exe nor distlib exists: skips only on execution.
        with (
            patch.object(os, "name", "nt"),
            patch(f"{__name__}._windows_trampoline_bytes", return_value=None),
            patch(f"{__name__}._public_distlib_launcher", return_value=None),
        ):
            self.fake_command("demo_missing", "print('unused')\n")
            self.assertTrue((self.tools / "demo_missing.exe").is_file())
            self.assertIsNotNone(self._windows_cli_unavailable)
            with self.assertRaises(unittest.SkipTest):
                self.require_executable_fixtures()

        # 4. _windows_trampoline_bytes invokes csc.exe once and caches per interpreter.
        fake_cache: dict[str, bytes | None] = {}

        def fake_csc(argv, **_kwargs):
            out_flag = next(a for a in argv if a.startswith("/out:"))
            Path(out_flag.split(":", 1)[1]).write_bytes(b"MZ-compiled")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch(f"{__name__}._WINDOWS_TRAMPOLINE_CACHE", fake_cache),
            patch(f"{__name__}._find_windows_csc", return_value=r"C:\Windows\csc.exe"),
            patch.object(subprocess, "run", side_effect=fake_csc) as run,
        ):
            first = _windows_trampoline_bytes(r"C:\Python311\python.exe")
            second = _windows_trampoline_bytes(r"C:\Python311\python.exe")
        self.assertEqual(first, b"MZ-compiled")
        self.assertEqual(second, b"MZ-compiled")
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
