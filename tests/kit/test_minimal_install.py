"""Minimal-footprint install, check_sync minimal mode, v0.2 -> minimal migration, and plugin manifests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))
from orca_agent_workflow import __version__, check_sync, install  # noqa: E402


class MinimalInstallBase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.base = Path(self.folder.name).resolve()
        self.target = self.base / "application"
        self.env = dict(os.environ, PYTHONPATH=str(SOURCE), PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("ORCA_AGENT_WORKFLOW_RUNTIME", None)

    def run_cli(self, *args, cwd=None, env=None):
        return subprocess.run(
            [sys.executable, "-m", "orca_agent_workflow", *args],
            cwd=cwd or self.base,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def init(self, *extra):
        return self.run_cli(
            "init",
            "--target",
            str(self.target),
            "--name",
            "Minimal App",
            "--repository",
            "example/minimal-app",
            "--coordinator",
            "claude",
            *extra,
        )

    def files(self):
        return sorted(
            p.relative_to(self.target).as_posix()
            for p in self.target.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(self.target).parts[:1]
        )


class MinimalInitTests(MinimalInstallBase):
    def test_preview_is_write_free_and_reports_minimal_mode_and_plugin_hints(self):
        result = self.init("--minimal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.target.exists())
        report = json.loads(result.stdout)
        self.assertFalse(report["applied"])
        self.assertEqual(report["install_mode"], "minimal")
        self.assertEqual(
            sorted(entry["path"] for entry in report["files"]),
            [".agents/workflow.json", ".gitignore", "AGENTS.md"],
        )
        self.assertTrue(all(entry["action"] == "create" for entry in report["files"]))
        self.assertEqual(report["executable"], [])
        hints = report["plugin_hints"]
        self.assertTrue(any("claude plugin marketplace add" in cmd for cmd in hints["claude"]))
        self.assertIn("npx skills add", hints["skills"])

    def test_apply_writes_exact_three_files_with_zero_kit_boilerplate(self):
        self.target.mkdir()
        (self.target / "README.md").write_text("existing app\n", encoding="utf-8")
        result = self.init("--minimal", "--check", "pytest -q", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["applied"])
        self.assertEqual(report["install_mode"], "minimal")
        self.assertIn(f"uvx orca-agent-workflow@{__version__} check", report["next"])

        self.assertEqual(
            self.files(),
            [".agents/workflow.json", ".gitignore", "AGENTS.md", "README.md"],
        )
        for absent in (
            ".claude",
            ".agents/skills",
            ".agents/docs",
            ".agents/workflow.py",
            ".agents/README.md",
            ".agents/WORKFLOW.md",
            ".agents/LICENSE",
            ".gitattributes",
            "CLAUDE.md",
        ):
            self.assertFalse((self.target / absent).exists(), absent)

        config = json.loads((self.target / ".agents/workflow.json").read_text(encoding="utf-8"))
        self.assertEqual(
            config["runtime"],
            {
                "package": "orca-agent-workflow",
                "version": __version__,
                "install_mode": "minimal",
            },
        )
        self.assertEqual(config["project"]["checks"], ["pytest -q"])

        gitignore = (self.target / ".gitignore").read_text(encoding="utf-8")
        self.assertEqual(gitignore, "# Orca agent workflow\n.tmp/\n")

        agents_md = (self.target / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(".agents/workflow.json", agents_md)
        self.assertIn(f"uvx orca-agent-workflow@{__version__}", agents_md)
        self.assertEqual(check_sync.check(self.target), [])

        # Re-running init --minimal --apply is completely idempotent.
        again = self.init("--minimal", "--check", "pytest -q", "--apply")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(
            {entry["action"] for entry in json.loads(again.stdout)["files"]},
            {"unchanged"},
        )

    def test_minimal_rejects_incompatible_flags_before_writing(self):
        for flag in ("--vendor", "--opencode", "--pre-push-hook"):
            with self.subTest(flag=flag):
                result = self.init("--minimal", flag, "--apply")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(flag, result.stderr)
                self.assertIn("--minimal", result.stderr)
                self.assertFalse(self.target.exists())

    def test_preserves_custom_agents_md_and_is_idempotent_on_rerun(self):
        self.target.mkdir()
        (self.target / "AGENTS.md").write_text(
            "Custom team instructions referencing .agents/workflow.json\n", encoding="utf-8"
        )
        (self.target / ".gitignore").write_text("dist/\n", encoding="utf-8")

        first = self.init("--minimal", "--apply")
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report["requires_merge"], ["AGENTS.md"])
        self.assertEqual(
            (self.target / "AGENTS.md").read_text(encoding="utf-8"),
            "Custom team instructions referencing .agents/workflow.json\n",
        )
        merge_candidate = self.target / install.MERGE_FOLDER / "AGENTS.md"
        self.assertTrue(merge_candidate.is_file())
        self.assertIn(f"uvx orca-agent-workflow@{__version__}", merge_candidate.read_text(encoding="utf-8"))

        gitignore = (self.target / ".gitignore").read_text(encoding="utf-8")
        self.assertTrue(gitignore.startswith("dist/\n"))
        self.assertIn(".tmp/", gitignore)
        self.assertNotIn(".agents/runtime/", gitignore)

        before = {p: (self.target / p).read_bytes() for p in self.files()}
        second = self.init("--minimal", "--apply")
        self.assertEqual(second.returncode, 0, second.stderr)
        actions = {entry["path"]: entry["action"] for entry in json.loads(second.stdout)["files"]}
        self.assertEqual(
            actions,
            {
                ".agents/workflow.json": "unchanged",
                ".gitignore": "unchanged",
                "AGENTS.md": "merge",
            },
        )
        self.assertEqual(before, {p: (self.target / p).read_bytes() for p in self.files()})


class MinimalCheckSyncTests(MinimalInstallBase):
    def setUp(self):
        super().setUp()
        result = self.init("--minimal", "--check", "python3 -m unittest", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)

    def _config_path(self) -> Path:
        return self.target / ".agents/workflow.json"

    def _write_config(self, config: dict) -> None:
        self._config_path().write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    def test_cli_check_passes_in_minimal_mode(self):
        result = self.run_cli("check", cwd=self.target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("minimal mode", result.stdout)

    def test_catches_invalid_checks_bad_model_ids_and_contract_errors(self):
        original = json.loads(self._config_path().read_text(encoding="utf-8"))

        # Blank check command
        bad_checks = json.loads(json.dumps(original))
        bad_checks["project"]["checks"] = ["   "]
        self._write_config(bad_checks)
        self.assertTrue(any("project.checks" in p for p in check_sync.check(self.target)))

        # Non-exact model ID
        bad_model = json.loads(json.dumps(original))
        bad_model["roles"]["planner"][0]["model"] = "latest"
        self._write_config(bad_model)
        self.assertTrue(any("exact model ID" in p for p in check_sync.check(self.target)))

        # Wrong reviewer_provider_differs_from_planner
        bad_policy = json.loads(json.dumps(original))
        bad_policy["reviewer_provider_differs_from_planner"] = "optional"
        self._write_config(bad_policy)
        self.assertTrue(
            any("reviewer_provider_differs_from_planner" in p for p in check_sync.check(self.target))
        )

        # Unknown install_mode
        bad_mode = json.loads(json.dumps(original))
        bad_mode["runtime"]["install_mode"] = "compact"
        self._write_config(bad_mode)
        self.assertTrue(any("install_mode" in p for p in check_sync.check(self.target)))

        # Restore valid config; test missing and non-referencing AGENTS.md
        self._write_config(original)
        self.assertEqual(check_sync.check(self.target), [])

        (self.target / "AGENTS.md").write_text("# Unrelated notes\n", encoding="utf-8")
        self.assertTrue(any("AGENTS.md" in p for p in check_sync.check(self.target)))

        (self.target / "AGENTS.md").unlink()
        self.assertIn("Missing workflow file: AGENTS.md", check_sync.check(self.target))

    def test_full_mode_still_requires_full_files(self):
        config = json.loads(self._config_path().read_text(encoding="utf-8"))
        config["runtime"]["install_mode"] = "full"
        self._write_config(config)
        problems = check_sync.check(self.target)
        self.assertIn("Missing shared skill: start-task", problems)
        self.assertIn("Missing workflow file: .agents/workflow.py", problems)
        self.assertIn("Missing workflow file: CLAUDE.md", problems)


class MigrateMinimalTests(MinimalInstallBase):
    def setUp(self):
        super().setUp()
        result = self.init(
            "--check",
            "pytest -q",
            "--opencode",
            "--pre-push-hook",
            "--apply",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Customize workflow.json settings to confirm migration preserves them.
        config_path = self.target / ".agents/workflow.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["max_fix_rounds"] = 4
        config["sensitive_patterns"] = ["deploy/*.yaml"]
        config["gates"]["timeout_seconds"] = 1200
        config["gates"]["dockerfile"] = "ops/gate.Dockerfile"
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

        # User modifies one installed kit file and adds a custom skill file.
        readme = self.target / ".agents/README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "\nTeam note.\n", encoding="utf-8")
        custom_skill = self.target / ".agents/skills/team-custom/SKILL.md"
        custom_skill.parent.mkdir(parents=True, exist_ok=True)
        custom_skill.write_text("# Team custom skill\n", encoding="utf-8")

    def migrate(self, *extra):
        return self.run_cli("migrate", "--target", str(self.target), *extra)

    def test_preview_is_write_free_and_apply_shrinks_without_deleting(self):
        before = {p: (self.target / p).read_bytes() for p in self.files()}

        preview = self.migrate("--minimal")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        preview_report = json.loads(preview.stdout)
        self.assertFalse(preview_report["applied"])
        self.assertEqual(preview_report["install_mode"], "minimal")
        self.assertEqual(before, {p: (self.target / p).read_bytes() for p in self.files()})

        applied = self.migrate("--minimal", "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        report = json.loads(applied.stdout)
        self.assertTrue(report["applied"])
        self.assertEqual(report["install_mode"], "minimal")
        self.assertIn("AGENTS.md", report["requires_merge"])
        self.assertTrue((self.target / install.MERGE_FOLDER / "AGENTS.md").is_file())

        # Config updated to minimal while preserving all custom settings.
        config = json.loads((self.target / ".agents/workflow.json").read_text(encoding="utf-8"))
        self.assertEqual(config["runtime"]["install_mode"], "minimal")
        self.assertEqual(config["runtime"]["version"], __version__)
        self.assertEqual(config["project"]["checks"], ["pytest -q"])
        self.assertEqual(config["max_fix_rounds"], 4)
        self.assertEqual(config["sensitive_patterns"], ["deploy/*.yaml"])
        self.assertEqual(config["gates"]["timeout_seconds"], 1200)
        self.assertEqual(config["gates"]["dockerfile"], "ops/gate.Dockerfile")

        # Classification: unmodified boilerplate -> removable; modified/extra -> review_before_removing.
        removable = set(report["removable"])
        review = set(report["review_before_removing"])
        for expected_removable in (
            ".agents/workflow.py",
            ".agents/WORKFLOW.md",
            ".agents/LICENSE",
            ".agents/docs/task-permissions.md",
            ".agents/skills/start-task/SKILL.md",
            ".claude/skills/start-task/SKILL.md",
            ".opencode/commands/start-task.md",
            "CLAUDE.md",
            ".gitattributes",
            ".githooks/pre-push",
        ):
            self.assertIn(expected_removable, removable, expected_removable)
            self.assertNotIn(expected_removable, review, expected_removable)
            # Never deleted automatically.
            self.assertTrue((self.target / expected_removable).is_file(), expected_removable)

        self.assertIn(".agents/README.md", review)
        self.assertNotIn(".agents/README.md", removable)
        self.assertIn(".agents/skills/team-custom/SKILL.md", review)
        self.assertNotIn(".agents/skills/team-custom/SKILL.md", removable)

        # check_sync passes immediately after migrate --minimal --apply.
        self.assertEqual(check_sync.check(self.target), [])

        # check_sync still passes after deleting every file listed under removable.
        for relative in report["removable"]:
            (self.target / relative).unlink()
        self.assertEqual(check_sync.check(self.target), [])

        # Re-running migrate --minimal reports already configured for minimal mode.
        rerun = self.migrate("--minimal")
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        rerun_report = json.loads(rerun.stdout)
        self.assertIn("already configured for minimal mode", " ".join(rerun_report["notes"]))
        self.assertEqual(rerun_report["removable"], [])

    def test_migrate_minimal_rejects_vendor_and_missing_config(self):
        bad_vendor = self.migrate("--minimal", "--vendor")
        self.assertNotEqual(bad_vendor.returncode, 0)
        self.assertIn("--vendor", bad_vendor.stderr)

        empty = self.base / "empty"
        empty.mkdir()
        missing = self.run_cli("migrate", "--target", str(empty), "--minimal")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(".agents/workflow.json", missing.stderr)


class PluginManifestTests(unittest.TestCase):
    EXPECTED_SKILLS = (
        "./.agents/skills/start-task",
        "./.agents/skills/spec-and-delegate",
        "./.agents/skills/review-pr",
        "./.agents/skills/project-handoff",
        "./.agents/skills/session-recover",
        "./skills/setup-orca-workflow",
    )

    def _assert_skills_exist(self, skills: list[str], source: str) -> None:
        self.assertIsInstance(skills, list, source)
        self.assertEqual(set(skills), set(self.EXPECTED_SKILLS), source)
        for rel in skills:
            with self.subTest(manifest=source, skill=rel):
                self.assertTrue(rel.startswith("./"), rel)
                skill_dir = (ROOT / rel).resolve()
                self.assertTrue(skill_dir.is_relative_to(ROOT.resolve()), rel)
                self.assertTrue(skill_dir.is_dir(), f"Missing skill directory: {rel}")
                self.assertTrue((skill_dir / "SKILL.md").is_file(), f"Missing SKILL.md in {rel}")

    def test_claude_plugin_manifest(self):
        path = ROOT / ".claude-plugin/plugin.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "orca-agent-workflow")
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["license"], "MIT")
        self.assertEqual(data["repository"], "https://github.com/diarsabri/orca-agent-workflow")
        self._assert_skills_exist(data["skills"], ".claude-plugin/plugin.json")

    def test_claude_marketplace_manifest(self):
        path = ROOT / ".claude-plugin/marketplace.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "orca-agent-workflow")
        self.assertEqual(data["metadata"]["version"], __version__)
        plugins = data["plugins"]
        self.assertEqual(len(plugins), 1)
        plugin = plugins[0]
        self.assertEqual(plugin["name"], "orca-agent-workflow")
        self.assertEqual(plugin["version"], __version__)
        self.assertEqual(plugin["license"], "MIT")
        self.assertEqual(plugin["repository"], "https://github.com/diarsabri/orca-agent-workflow")
        source_dir = (ROOT / plugin["source"]).resolve()
        self.assertTrue(source_dir.is_relative_to(ROOT.resolve()))
        self.assertTrue((source_dir / ".claude-plugin/plugin.json").is_file())
        self._assert_skills_exist(plugin["skills"], ".claude-plugin/marketplace.json")

    def test_codex_plugin_manifest(self):
        path = ROOT / ".codex-plugin/plugin.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "orca-agent-workflow")
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["license"], "MIT")
        self.assertEqual(data["repository"], "https://github.com/diarsabri/orca-agent-workflow")
        self._assert_skills_exist(data["skills"], ".codex-plugin/plugin.json")


if __name__ == "__main__":
    unittest.main()
