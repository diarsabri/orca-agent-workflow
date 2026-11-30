"""Release-hygiene checks: version-pin consistency, sensitive.json rules, and packaging metadata."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))
from orca_agent_workflow import __version__, install, task_scope  # noqa: E402

ENTRY_POINT_DOCS = (
    "README.md",
    "INSTALL.md",
    "docs/getting-started.md",
    "docs/installed-files.md",
    "skills/setup-orca-workflow/SKILL.md",
)

VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*[A-Za-z0-9])?", re.ASCII)
VERSION_PIN_RE = re.compile(
    r"orca-agent-workflow@(?P<prefix>v?)(?P<version>\d+\.\d+(?:\.\d+)*(?:[A-Za-z0-9.+-]*[A-Za-z0-9])?)",
    re.ASCII,
)
WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:", re.ASCII)
USER_PATH_RE = re.compile(r"(?:^|/)(?:users|home)/", re.ASCII)


def find_stale_version_pins(text: str, current_version: str) -> list[str]:
    """Return any numeric orca-agent-workflow@<version> pins that differ from current_version."""
    return [
        match.group(0)
        for match in VERSION_PIN_RE.finditer(text)
        if match.group("version") != current_version
    ]


def validate_sensitive_patterns(data: object) -> list[str]:
    """Validate sensitive.json structure and pattern hygiene; returns a list of errors."""
    if not isinstance(data, dict):
        return ["sensitive.json must decode to a JSON object"]
    patterns = data.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        return ["sensitive.json must contain a non-empty 'patterns' list"]

    errors: list[str] = []
    seen: set[str] = set()
    for index, pattern in enumerate(patterns):
        label = f"patterns[{index}]"
        if not isinstance(pattern, str):
            errors.append(f"{label}: expected string, got {type(pattern).__name__}")
            continue
        if not pattern or pattern.strip() != pattern or any(ch.isspace() for ch in pattern):
            errors.append(f"{label}: empty or whitespace-containing pattern {pattern!r}")
            continue
        if pattern != pattern.lower() or pattern != pattern.casefold():
            errors.append(f"{label}: pattern must be lowercase: {pattern!r}")
        if pattern in seen:
            errors.append(f"{label}: duplicate pattern {pattern!r}")
        seen.add(pattern)
        if "\\" in pattern:
            errors.append(f"{label}: backslashes are not allowed in POSIX glob {pattern!r}")
        if (
            pattern.startswith("/")
            or pattern.startswith("~")
            or WINDOWS_DRIVE_RE.match(pattern)
            or Path(pattern).is_absolute()
        ):
            errors.append(f"{label}: absolute or home-relative path not allowed: {pattern!r}")
        if ".." in pattern:
            errors.append(f"{label}: parent traversal '..' not allowed: {pattern!r}")
        if "//" in pattern or pattern.endswith("/"):
            errors.append(f"{label}: malformed path separators in {pattern!r}")
        if USER_PATH_RE.search(pattern.lower()):
            errors.append(f"{label}: personal/user path not allowed: {pattern!r}")
    return errors


class ReleaseHygieneTests(unittest.TestCase):
    def test_runtime_version_matches_repo_and_template_configs(self):
        self.assertIsInstance(__version__, str)
        self.assertRegex(__version__, f"^{VERSION_RE.pattern}$")

        repo_config = json.loads((ROOT / ".agents/workflow.json").read_text(encoding="utf-8"))
        self.assertEqual(repo_config["runtime"]["package"], "orca-agent-workflow")
        self.assertEqual(repo_config["runtime"]["version"], __version__)

        template_paths = [ROOT / "src/orca_agent_workflow/template/agents/workflow.json"]
        runtime_template = install.TEMPLATE / "agents/workflow.json"
        if runtime_template.resolve() != template_paths[0].resolve():
            template_paths.append(runtime_template)

        for template_path in template_paths:
            with self.subTest(template=str(template_path)):
                template_config = json.loads(template_path.read_text(encoding="utf-8"))
                self.assertEqual(template_config["runtime"]["package"], "orca-agent-workflow")
                self.assertIn(template_config["runtime"]["version"], ("@@VERSION@@", __version__))

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).resolve() / "sample-project"
            args = argparse.Namespace(
                name=None,
                repository=None,
                stack="other",
                check=[],
                coordinator="claude",
                antigravity_planner=None,
            )
            rendered = json.loads(install.render_config(target, args).decode("utf-8"))
            self.assertEqual(rendered["runtime"]["package"], "orca-agent-workflow")
            self.assertEqual(rendered["runtime"]["version"], __version__)

    def test_entry_point_docs_pin_current_version_without_stale_pins(self):
        expected_init = f"uvx orca-agent-workflow@{__version__} init"
        for relative in ENTRY_POINT_DOCS:
            with self.subTest(doc=relative):
                text = (ROOT / relative).read_text(encoding="utf-8")
                self.assertIn(expected_init, text)
                self.assertEqual(
                    find_stale_version_pins(text, __version__),
                    [],
                    f"Stale version pin(s) found in {relative}",
                )

    def test_stale_version_pin_detector_catches_mismatches_and_ignores_placeholders(self):
        sample = "\n".join(
            [
                f"uvx orca-agent-workflow@{__version__} init",
                f"git+https://github.com/diarsabri/orca-agent-workflow@v{__version__}",
                "uvx orca-agent-workflow@<version> init",
                "uvx orca-agent-workflow@VERSION migrate",
                "uvx orca-agent-workflow@BASE_PINNED_VERSION review-gate",
                "uvx orca-agent-workflow@0.1.0 init",
                "git+https://github.com/diarsabri/orca-agent-workflow@v0.1.9",
            ]
        )
        self.assertEqual(
            find_stale_version_pins(sample, __version__),
            ["orca-agent-workflow@0.1.0", "orca-agent-workflow@v0.1.9"],
        )

    def test_sensitive_json_hygiene(self):
        paths = [ROOT / "src/orca_agent_workflow/sensitive.json"]
        if task_scope.SENSITIVE_FILE.resolve() != paths[0].resolve():
            paths.append(task_scope.SENSITIVE_FILE)

        for path in paths:
            with self.subTest(path=str(path)):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(validate_sensitive_patterns(data), [])

        loaded = task_scope.sensitive_patterns()
        repo_patterns = json.loads(paths[0].read_text(encoding="utf-8"))["patterns"]
        self.assertEqual(loaded, repo_patterns)

    def test_sensitive_pattern_validator_rejects_unhygienic_entries(self):
        self.assertTrue(validate_sensitive_patterns([]))
        self.assertTrue(validate_sensitive_patterns({"patterns": []}))
        bad_cases = [
            ["Makefile"],
            ["pyproject.toml", "pyproject.toml"],
            [""],
            [" pyproject.toml"],
            ["my config.json"],
            ["/etc/passwd"],
            ["C:/secret.txt"],
            ["~/.ssh/config"],
            ["../outside.txt"],
            ["foo\\bar.py"],
            ["users/example/key"],
            ["home/example/key"],
        ]
        for patterns in bad_cases:
            with self.subTest(patterns=patterns):
                self.assertTrue(validate_sensitive_patterns({"patterns": patterns}))

    def test_pyproject_dynamic_version_and_zero_dependencies(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = data["project"]
        self.assertEqual(project["name"], "orca-agent-workflow")
        self.assertIn("version", project.get("dynamic", []))
        self.assertNotIn("version", project)

        attr = data["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        self.assertEqual(attr, "orca_agent_workflow.__version__")
        module_name, attr_name = attr.rsplit(".", 1)
        resolved_version = getattr(importlib.import_module(module_name), attr_name)
        self.assertEqual(resolved_version, __version__)

        self.assertEqual(project.get("dependencies"), [])
        self.assertFalse(project.get("optional-dependencies"))


if __name__ == "__main__":
    unittest.main()
