"""Unit tests for the extensible ProviderAdapter registry and reviewer selection."""

import os
import re
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or ROOT / "src")
sys.path.insert(0, str(SOURCE))

from orca_agent_workflow import (  # noqa: E402
    codex_review,
    executables,
    providers,
    review_gate,
)


class BuiltinProviderAdapterTests(unittest.TestCase):
    def test_builtin_adapters_metadata_and_roles(self):
        expected = {
            "claude": {
                "roles": frozenset({"coordinator", "planner", "implementer", "reviewer"}),
                "binary_name": "claude",
                "model_evidence": "claude-launch-receipt",
                "requires_qualification": False,
            },
            "codex": {
                "roles": frozenset({"coordinator", "planner", "reviewer"}),
                "binary_name": "codex",
                "model_evidence": "codex-session-turn-context",
                "requires_qualification": True,
            },
            "antigravity": {
                "roles": frozenset({"planner"}),
                "binary_name": "agy",
                "model_evidence": "client-reported",
                "requires_qualification": False,
            },
            "gemini": {
                "roles": frozenset({"planner", "reviewer"}),
                "binary_name": "gemini",
                "model_evidence": "gemini-session-metadata",
                "requires_qualification": True,
            },
        }
        self.assertEqual(set(providers.PROVIDERS), set(expected))
        for name, spec in expected.items():
            adapter = providers.get_provider(name)
            self.assertIsNotNone(adapter, name)
            assert adapter is not None
            with self.subTest(provider=name):
                self.assertEqual(adapter.name, name)
                self.assertEqual(adapter.roles, spec["roles"])
                self.assertEqual(adapter.binary_name, spec["binary_name"])
                self.assertEqual(adapter.model_evidence, spec["model_evidence"])
                self.assertIs(adapter.requires_qualification, spec["requires_qualification"])
                for role in providers.VALID_ROLES:
                    self.assertEqual(adapter.supports_role(role), role in spec["roles"])
                self.assertFalse(adapter.supports_role("unknown"))
                self.assertFalse(adapter.supports_role(""))

        self.assertEqual(providers.coordinator_agents(), ("claude", "codex"))
        self.assertEqual(
            [p.name for p in providers.list_providers()],
            ["claude", "codex", "antigravity", "gemini"],
        )
        self.assertEqual(
            [p.name for p in providers.list_providers(role="implementer")],
            ["claude"],
        )
        self.assertEqual(
            [p.name for p in providers.list_providers(role="reviewer")],
            ["claude", "codex", "gemini"],
        )
        self.assertEqual(
            [p.name for p in providers.list_providers(role="planner")],
            ["claude", "codex", "antigravity", "gemini"],
        )
        self.assertEqual(providers.list_providers(role="nonexistent"), [])

    def test_exact_model_validation_for_all_builtin_providers(self):
        valid_by_agent = {
            "claude": (
                ("claude-opus-5-5", None),
                ("claude-sonnet-4-5-20250929", "implementer"),
                ("claude-opus-4-6[1m]", "reviewer"),
                ("claude-3-5-sonnet-20241022", "coordinator"),
            ),
            "codex": (
                ("gpt-6.1-sol", None),
                ("gpt-5.2-codex-mini", "reviewer"),
                ("o3", "planner"),
                ("o4-mini", "coordinator"),
            ),
            "antigravity": (
                ("gemini-4-neon-low", "planner"),
                ("gemini-4-neon-medium", "planner"),
                ("gemini-4-neon-high", "planner"),
                ("gemini-4-neon-xhigh", "planner"),
            ),
            "gemini": (
                ("gemini-2.5-pro", None),
                ("gemini-3-flash-preview", "reviewer"),
                ("gemini-2.5-flash-lite", "planner"),
            ),
        }
        for agent, cases in valid_by_agent.items():
            for model, role in cases:
                with self.subTest(agent=agent, model=model, role=role):
                    self.assertTrue(providers.exact_model(agent, model, role=role))
                    self.assertTrue(review_gate.exact_model(agent, model, role=role))

        # Role mismatches must fail closed.
        disallowed_roles = (
            ("antigravity", "gemini-4-neon-high", None),
            ("antigravity", "gemini-4-neon-high", "coordinator"),
            ("antigravity", "gemini-4-neon-high", "implementer"),
            ("antigravity", "gemini-4-neon-high", "reviewer"),
            ("codex", "gpt-6.1-sol", "implementer"),
            ("gemini", "gemini-2.5-pro", "coordinator"),
            ("gemini", "gemini-2.5-pro", "implementer"),
        )
        for agent, model, role in disallowed_roles:
            with self.subTest(agent=agent, model=model, role=role):
                self.assertFalse(providers.exact_model(agent, model, role=role))
                self.assertFalse(review_gate.exact_model(agent, model, role=role))

    def test_alias_and_malformed_model_rejection(self):
        bad_cases = (
            ("claude", "opus", None),
            ("claude", "claude-latest", "reviewer"),
            ("claude", "claude-opus-5-5;id", "implementer"),
            ("codex", "gpt", None),
            ("codex", "gpt-5-latest", "reviewer"),
            ("codex", "o3-auto", "planner"),
            ("antigravity", "gemini-4-neon", "planner"),
            ("antigravity", "gemini-4-neon-max", "planner"),
            ("antigravity", "gemini-4-neon-HIGH", "planner"),
            ("antigravity", "gemini-2.5-pro", "planner"),
            ("gemini", "gemini-pro", "reviewer"),
            ("gemini", "gemini-2.5-pro-latest", "reviewer"),
            ("gemini", "gemini-2.5-default", "planner"),
            ("unknown", "claude-opus-5-5", None),
            (None, "claude-opus-5-5", None),
            (123, "claude-opus-5-5", None),
            ("claude", None, None),
            ("claude", 42, None),
        )
        for agent, model, role in bad_cases:
            with self.subTest(agent=agent, model=model, role=role):
                self.assertFalse(providers.exact_model(agent, model, role=role))

        # Non-string provider lookups return None safely (including unhashable inputs).
        for bad_name in (None, 123, {}, []):
            self.assertIsNone(providers.get_provider(bad_name))

    def test_review_gate_model_id_backward_compatibility(self):
        self.assertEqual(set(review_gate.MODEL_ID), {"claude", "codex", "gemini"})
        for name in ("claude", "codex", "gemini"):
            self.assertIs(review_gate.MODEL_ID[name], providers.PROVIDERS[name].model_pattern)

    def test_resolve_executable_delegates_to_safe_host_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            checkout = base / "checkout"
            bin_dir = base / "bin"
            checkout.mkdir()
            bin_dir.mkdir()

            def make_tool(name: str, windows: bool = False) -> Path:
                path = bin_dir / (f"{name}.exe" if windows else name)
                path.write_text("#!/bin/sh\n", encoding="utf-8")
                if not windows:
                    path.chmod(0o755)
                return path

            with patch.dict(os.environ, {"PATH": str(bin_dir)}):
                if os.name == "nt":
                    claude_exe = make_tool("claude", windows=True)
                    codex_exe = make_tool("codex", windows=True)
                    agy_exe = make_tool("agy", windows=True)
                    gemini_exe = make_tool("gemini", windows=True)
                else:
                    claude_exe = make_tool("claude")
                    codex_exe = make_tool("codex")
                    agy_exe = make_tool("agy")
                    gemini_exe = make_tool("gemini")

                for name, expected in (
                    ("claude", claude_exe),
                    ("codex", codex_exe),
                    ("antigravity", agy_exe),
                    ("gemini", gemini_exe),
                ):
                    adapter = providers.get_provider(name)
                    assert adapter is not None
                    with self.subTest(provider=name):
                        self.assertEqual(
                            Path(adapter.resolve_executable(checkout)).resolve(),
                            expected.resolve(),
                        )

            # Claude delegates specifically to executables.claude_executable.
            claude = providers.get_provider("claude")
            assert claude is not None
            with patch.object(
                executables, "claude_executable", return_value="/safe/claude"
            ) as mock_claude:
                self.assertEqual(claude.resolve_executable(checkout), "/safe/claude")
                mock_claude.assert_called_once_with(checkout, windows=None)

            # Windows batch shims are refused via executables.host_executable.
            batch_dir = base / "win-batch"
            batch_dir.mkdir()
            (batch_dir / "codex.cmd").write_text("@echo off\r\n", encoding="utf-8")
            codex = providers.get_provider("codex")
            assert codex is not None
            with patch.dict(os.environ, {"PATH": str(batch_dir)}):
                with self.assertRaisesRegex(ValueError, "batch launcher"):
                    codex.resolve_executable(checkout, windows=True)

            # Provider with binary_name=None fails cleanly with ValueError.
            no_cli = providers.ProviderAdapter(
                name="api-only",
                roles=frozenset({"planner"}),
                model_pattern=re.compile(r"api-v\d+", re.ASCII),
                binary_name=None,
            )
            with self.assertRaisesRegex(ValueError, "no configured CLI executable"):
                no_cli.resolve_executable(checkout)


class CustomProviderRegistrationTests(unittest.TestCase):
    def test_provider_adapter_validation_and_immutability(self):
        adapter = providers.ProviderAdapter(
            name="custom",
            roles=frozenset({"planner", "reviewer"}),
            model_pattern=re.compile(r"custom-\d+\.\d+", re.ASCII),
            binary_name="custom-cli",
        )
        with self.assertRaises(FrozenInstanceError):
            adapter.name = "mutated"  # type: ignore[misc]
        with self.assertRaisesRegex(ValueError, "non-empty"):
            providers.ProviderAdapter(
                name="  ",
                roles=frozenset({"planner"}),
                model_pattern=re.compile(r"x"),
            )
        with self.assertRaisesRegex(ValueError, "Unknown provider roles"):
            providers.ProviderAdapter(
                name="bad-role",
                roles=frozenset({"admin"}),
                model_pattern=re.compile(r"x"),
            )
        with self.assertRaisesRegex(ValueError, "Unknown roles in role_model_patterns"):
            providers.ProviderAdapter(
                name="bad-role-pattern",
                roles=frozenset({"planner"}),
                model_pattern=re.compile(r"x"),
                role_model_patterns={"admin": re.compile(r"y")},
            )
        with self.assertRaises(TypeError):
            providers.ProviderAdapter(
                name="bad-pattern",
                roles=frozenset({"planner"}),
                model_pattern="not-compiled",  # type: ignore[arg-type]
            )

    def test_dynamic_register_unregister_and_context_manager(self):
        custom = providers.ProviderAdapter(
            name="mistral",
            roles=frozenset({"coordinator", "planner", "reviewer"}),
            model_pattern=re.compile(r"mistral-large-\d{4}", re.ASCII),
            binary_name="mistral",
            model_evidence="mistral-receipt",
            requires_qualification=True,
        )
        self.addCleanup(providers.unregister_provider, "mistral")

        providers.register_provider(custom)
        self.assertIs(providers.get_provider("mistral"), custom)
        self.assertIn("mistral", providers.coordinator_agents())
        self.assertTrue(providers.exact_model("mistral", "mistral-large-2505", role="reviewer"))
        self.assertTrue(review_gate.exact_model("mistral", "mistral-large-2505", role="reviewer"))
        self.assertFalse(providers.exact_model("mistral", "mistral-large-2505", role="implementer"))
        self.assertFalse(providers.exact_model("mistral", "mistral-latest", role="reviewer"))

        # Duplicate registration is refused without replace=True.
        with self.assertRaisesRegex(ValueError, "already registered"):
            providers.register_provider(custom)

        replacement = providers.ProviderAdapter(
            name="mistral",
            roles=frozenset({"reviewer"}),
            model_pattern=re.compile(r"mistral-small-\d{4}", re.ASCII),
            binary_name="mistral",
        )
        providers.register_provider(replacement, replace=True)
        self.assertIs(providers.get_provider("mistral"), replacement)
        self.assertNotIn("mistral", providers.coordinator_agents())
        self.assertTrue(providers.exact_model("mistral", "mistral-small-2505", role="reviewer"))

        removed = providers.unregister_provider("mistral")
        self.assertIs(removed, replacement)
        self.assertIsNone(providers.get_provider("mistral"))
        self.assertIsNone(providers.unregister_provider("mistral"))

        # Context manager registers temporarily and restores cleanly on exit.
        with providers.temporary_provider(custom) as active:
            self.assertIs(active, custom)
            self.assertIs(providers.get_provider("mistral"), custom)
            policy = {
                "version": 2,
                "roles": {
                    "reviewer": [
                        {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                        {"agent": "mistral", "model": "mistral-large-2505", "enabled": True},
                    ]
                },
            }
            selected, hint = providers.select_reviewer(policy, planner_agent="claude")
            self.assertEqual(selected, {"agent": "mistral", "model": "mistral-large-2505", "enabled": True})
            self.assertIsNone(hint)
        self.assertIsNone(providers.get_provider("mistral"))

    def test_codex_review_rejects_alias_via_provider_registry(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(codex_review, "require_posix"),
        ):
            base = Path(tmp).resolve()
            with self.assertRaisesRegex(ValueError, "exact model ID"):
                codex_review.run(
                    base / "manifest.json",
                    base / "brief.md",
                    base / "policy.json",
                    "gpt-latest",
                    base / "out",
                    base / "qual.json",
                )


class SelectReviewerTests(unittest.TestCase):
    def setUp(self):
        self.claude = {"agent": "claude", "model": "claude-opus-5-5", "enabled": True}
        self.codex = {"agent": "codex", "model": "gpt-6.1-sol", "enabled": True}
        self.gemini = {"agent": "gemini", "model": "gemini-2.5-pro", "enabled": True}

    def policy(self, reviewers):
        return {
            "version": 2,
            "repository": "example/project",
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": {"reviewer": reviewers},
        }

    def test_cross_provider_preference(self):
        policy = self.policy([self.claude, self.codex])
        chosen, hint = providers.select_reviewer(policy, planner_agent="claude")
        self.assertEqual(chosen, self.codex)
        self.assertIsNone(hint)

        chosen, hint = providers.select_reviewer(policy, planner_agent="codex")
        self.assertEqual(chosen, self.claude)
        self.assertIsNone(hint)

        # Antigravity planner gets the first enabled reviewer with no fallback hint.
        chosen, hint = providers.select_reviewer(policy, planner_agent="antigravity")
        self.assertEqual(chosen, self.claude)
        self.assertIsNone(hint)

    def test_explicit_preferred_agent(self):
        policy = self.policy([self.claude, self.codex, self.gemini])
        chosen, hint = providers.select_reviewer(
            policy, planner_agent="claude", preferred_agent="gemini"
        )
        self.assertEqual(chosen, self.gemini)
        self.assertIsNone(hint)

        # Explicitly choosing the planner's own provider while another is enabled emits a hint.
        chosen, hint = providers.select_reviewer(
            policy, planner_agent="claude", preferred_agent="claude"
        )
        self.assertEqual(chosen, self.claude)
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("cross_provider_fallback", hint)

        # Requesting a disabled preferred agent falls back to cross-provider selection.
        disabled_gemini = {**self.gemini, "enabled": False}
        policy_disabled = self.policy([self.claude, self.codex, disabled_gemini])
        chosen, hint = providers.select_reviewer(
            policy_disabled, planner_agent="claude", preferred_agent="gemini"
        )
        self.assertEqual(chosen, self.codex)
        self.assertIsNone(hint)

    def test_single_provider_fallback_and_human_or_omitted_planner(self):
        disabled_codex = {**self.codex, "enabled": False}
        policy = self.policy([self.claude, disabled_codex])

        chosen, hint = providers.select_reviewer(policy, planner_agent="claude")
        self.assertEqual(chosen, self.claude)
        self.assertIsNotNone(hint)

        for planner in (None, "human"):
            with self.subTest(planner=planner):
                chosen, hint = providers.select_reviewer(policy, planner_agent=planner)
                self.assertEqual(chosen, self.claude)
                self.assertIsNone(hint)

    def test_empty_malformed_disabled_or_ineligible_policies(self):
        cases = (
            {},
            {"roles": {}},
            {"roles": {"reviewer": []}},
            {"roles": {"reviewer": [{**self.claude, "enabled": False}]}},
            {"roles": {"reviewer": [{"agent": "claude", "model": "opus", "enabled": True}]}},
            {
                "roles": {
                    "reviewer": [
                        {"agent": "antigravity", "model": "gemini-4-neon-high", "enabled": True}
                    ]
                }
            },
            {"version": 1, "reviewer": self.claude},
            None,
        )
        for policy in cases:
            with self.subTest(policy=policy):
                self.assertEqual(
                    providers.select_reviewer(policy, planner_agent="claude"),  # type: ignore[arg-type]
                    (None, None),
                )


if __name__ == "__main__":
    unittest.main()
