"""Semantic rejection tests for review readiness; no providers or services."""

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The runtime under test: the kit's src/, or a vendored or installed copy.
sys.path.insert(
    0,
    os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME")
    or str(Path(__file__).resolve().parents[2] / "src"),
)
from orca_agent_workflow import __version__
from orca_agent_workflow import review_gate as gate

# The gate as the coordinator runs it: the package's command, in a fresh interpreter.
GATE = [sys.executable, "-m", "orca_agent_workflow", "review-gate"]
GATE_ENV = dict(os.environ, PYTHONPATH=str(Path(gate.__file__).resolve().parents[1]))


def workflow_config(policy, version=__version__):
    """The base commit's .agents/workflow.json holding a roles policy."""
    return {
        "version": 1,
        "runtime": {"package": "orca-agent-workflow", "version": version},
        "project": {"name": "Example", "repository": policy["repository"]},
        "reviewer_provider_differs_from_planner": policy.get(
            "reviewer_provider_differs_from_planner"
        ),
        "roles": policy["roles"],
    }


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.policy = {
            "version": 2,
            "repository": "example/project",
            "reviewer_provider_differs_from_planner": "preferred",
            "roles": {
                "planner": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "codex", "model": "gpt-6.1-sol", "enabled": True},
                ],
                "reviewer": [
                    {"agent": "claude", "model": "claude-opus-5-5", "enabled": True},
                    {"agent": "codex", "model": "gpt-6.1-sol", "enabled": False},
                ]
            },
        }
        self.record = {
            "version": 1,
            "repository": "example/project",
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "policy_sha256": "c" * 64,
            "planner": {"agent": "claude", "model": "claude-opus-5-5"},
            "verdict": "pass",
            "implementation_authorship": "agent",
            "implementer_session_id": "writer-session",
            "reviewer": {
                "agent": "claude",
                "requested_model": "claude-opus-5-5",
                "effective_model": "claude-opus-5-5",
                "session_id": "review-session",
                "dispatch_id": "review-dispatch",
                "fresh_session": True,
            },
            "coverage": {
                "complete_diff": True,
                "acceptance_criteria": True,
                "test_evidence": True,
            },
            "findings": [],
            "sensitive_files_reviewed": [],
            "summary": "No blocking findings.",
            "launch_receipt_sha256": "d" * 64,
            "review_report_sha256": "e" * 64,
        }

    def errors(self, record=None):
        return gate.validate_review(
            self.record if record is None else record,
            self.policy,
            head="a" * 40,
            base="b" * 40,
            policy_digest="c" * 64,
        )

    def test_complete_independent_review_passes(self):
        self.assertEqual(self.errors(), [])

    def test_unknown_author_cannot_pass_as_independent(self):
        for author in (None, "", 42):
            record = copy.deepcopy(self.record)
            record["implementer_session_id"] = author
            self.assertTrue(self.errors(record))
        self.record["implementation_authorship"] = "unknown"
        self.assertTrue(self.errors())
        self.record["implementation_authorship"] = "human"
        self.record["implementer_session_id"] = None
        self.assertEqual(self.errors(), [])

    def test_head_base_policy_and_repository_changes_invalidate_review(self):
        for field in ("head_sha", "base_sha", "policy_sha256", "repository"):
            record = copy.deepcopy(self.record)
            record[field] = "changed"
            with self.subTest(field=field):
                self.assertTrue(self.errors(record))

    def test_wrong_model_unknown_model_and_alias_fail(self):
        for model in (None, "opus", "claude-sonnet-5-5", "gpt-6.1-terra"):
            record = copy.deepcopy(self.record)
            record["reviewer"]["effective_model"] = model
            with self.subTest(model=model):
                self.assertTrue(self.errors(record))

    def test_reviewer_must_be_an_enabled_policy_profile(self):
        for agent, model in (
            ("claude", "claude-sonnet-5-5"),
            ("codex", "gpt-6.1-sol"),
            ("codex", "claude-opus-5-5"),
        ):
            record = copy.deepcopy(self.record)
            record["reviewer"].update(agent=agent, requested_model=model, effective_model=model)
            with self.subTest(agent=agent, model=model):
                self.assertIn(
                    "reviewer is not an enabled exact policy profile", self.errors(record)
                )

    def test_enabled_cross_provider_reviewer_passes_with_disclosed_evidence(self):
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        self.record["reviewer"].update(
            agent="codex", requested_model="gpt-6.1-sol", effective_model="gpt-6.1-sol"
        )
        self.assertIn(
            "Codex reviewer needs codex-session-turn-context model evidence", self.errors()
        )
        self.record["reviewer"].update(
            model_evidence="codex-session-turn-context", qualification_sha256="f" * 64
        )
        self.assertEqual(self.errors(), [])

    def test_single_provider_policy_reviews_same_provider_without_fallback(self):
        self.assertEqual(self.errors(), [])
        self.record["cross_provider_fallback"] = {"reason": "unqualified"}
        self.assertIn(
            "cross_provider_fallback is only valid for a same-provider review", self.errors()
        )

    def test_same_provider_review_needs_disclosed_fallback_when_other_is_enabled(self):
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        expected = "same-provider review needs a cross_provider_fallback reason"
        self.assertIn(expected, self.errors())
        for reason in ("preference", None, ""):
            self.record["cross_provider_fallback"] = {"reason": reason}
            with self.subTest(reason=reason):
                self.assertIn(expected, self.errors())
        for reason in sorted(gate.FALLBACK_REASONS):
            self.record["cross_provider_fallback"] = {"reason": reason}
            with self.subTest(reason=reason):
                self.assertEqual(self.errors(), [])

    def test_codex_planner_reviewing_codex_needs_fallback_when_claude_is_enabled(self):
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        self.record["planner"] = {"agent": "codex", "model": "gpt-6.1-sol"}
        self.record["reviewer"].update(
            agent="codex",
            requested_model="gpt-6.1-sol",
            effective_model="gpt-6.1-sol",
            model_evidence="codex-session-turn-context",
            qualification_sha256="f" * 64,
        )
        self.assertIn(
            "same-provider review needs a cross_provider_fallback reason", self.errors()
        )
        self.record["cross_provider_fallback"] = {"reason": "quota_exhausted"}
        self.assertEqual(self.errors(), [])

    def test_malformed_fallback_is_reported_not_raised(self):
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        for fallback in (
            "quota_exhausted",
            ["quota_exhausted"],
            {"reason": ["quota_exhausted"]},
            {"reason": {"quota_exhausted": True}},
        ):
            self.record["cross_provider_fallback"] = fallback
            with self.subTest(fallback=fallback):
                self.assertIn(
                    "same-provider review needs a cross_provider_fallback reason",
                    self.errors(),
                )

    def test_neon_planner_requires_an_exact_profile_in_the_trusted_policy(self):
        planner = {"agent": "antigravity", "model": "gemini-4-neon-high"}
        self.record["planner"] = planner
        expected = "planner is not an enabled exact policy profile"
        self.assertIn(expected, self.errors())

        profile = {**planner, "enabled": True}
        self.policy["roles"]["planner"].append(profile)
        self.assertEqual(self.errors(), [])
        profile["enabled"] = False
        self.assertIn(expected, self.errors())
        profile["enabled"] = True
        for alias in ("neon", "gemini-4-neon", "gemini-4-neon-latest"):
            with self.subTest(alias=alias):
                self.record["planner"] = {**planner, "model": alias}
                profile["model"] = alias
                self.assertIn(expected, self.errors())

    def test_neon_profile_is_excluded_from_worker_and_reviewer_roles(self):
        profile = {"agent": "antigravity", "model": "gemini-4-neon-xhigh", "enabled": True}
        for role in ("implementer", "reviewer"):
            with self.subTest(role=role):
                self.policy["roles"][role] = [profile]
                self.assertEqual(gate.enabled_profiles(self.policy, role), [])
        self.policy["roles"]["planner"] = [profile]
        self.assertEqual(gate.enabled_profiles(self.policy, "planner"), [profile])

    def test_disabled_planner_profile_is_rejected(self):
        self.policy["roles"]["planner"][1]["enabled"] = False
        self.record["planner"] = {"agent": "codex", "model": "gpt-6.1-sol"}
        self.assertIn("planner is not an enabled exact policy profile", self.errors())

    def test_human_planner_rejects_fallback(self):
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        self.record["planner"] = {"agent": "human"}
        self.record["cross_provider_fallback"] = {"reason": "unqualified"}
        self.assertIn(
            "cross_provider_fallback is only valid for a same-provider review", self.errors()
        )

    def test_cross_provider_review_needs_no_fallback(self):
        self.record["planner"] = {"agent": "codex", "model": "gpt-6.1-sol"}
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        self.assertEqual(self.errors(), [])
        self.record["cross_provider_fallback"] = {"reason": "quota_exhausted"}
        self.assertIn(
            "cross_provider_fallback is only valid for a same-provider review", self.errors()
        )

    def test_planner_must_be_recorded_policy_profile_or_human(self):
        expected = "planner is not an enabled exact policy profile"
        for planner in (None, {}, {"agent": "codex", "model": "gpt-6.1-terra"}, "claude"):
            record = copy.deepcopy(self.record)
            record["planner"] = planner
            with self.subTest(planner=planner):
                self.assertIn(expected, self.errors(record))
        self.policy["roles"]["reviewer"][1]["enabled"] = True
        self.record["planner"] = {"agent": "human"}
        self.assertEqual(self.errors(), [])

    def test_policy_without_preference_skips_planner_checks(self):
        del self.policy["reviewer_provider_differs_from_planner"]
        del self.record["planner"]
        self.assertEqual(self.errors(), [])

    def test_alias_profiles_and_missing_sensitive_list_fail(self):
        self.policy["roles"]["reviewer"][0]["model"] = "opus"
        self.record["reviewer"].update(requested_model="opus", effective_model="opus")
        self.assertIn("trusted policy has no enabled reviewer profile", self.errors())
        record = copy.deepcopy(self.record)
        del record["sensitive_files_reviewed"]
        self.assertIn(
            "sensitive_files_reviewed must be an explicit list, including when empty",
            self.errors(record),
        )

    def test_policy_without_enabled_reviewer_or_old_shape_fails(self):
        for policy in (
            {"version": 2, "repository": "example/project", "roles": {"reviewer": []}},
            {
                "version": 1,
                "repository": "example/project",
                "reviewer": {"agent": "claude", "model": "claude-opus-5-5"},
            },
        ):
            self.policy = policy
            self.assertIn("trusted policy has no enabled reviewer profile", self.errors())

    def test_same_session_or_reused_reviewer_fails(self):
        self.record["reviewer"]["session_id"] = "writer-session"
        self.assertTrue(self.errors())
        self.record["reviewer"]["session_id"] = "other"
        self.record["reviewer"]["fresh_session"] = False
        self.assertTrue(self.errors())

    def test_unresolved_blockers_and_malformed_findings_fail(self):
        for findings in (
            None,
            [{"blocking": True, "status": "open"}],
            [{"blocking": "false", "status": "resolved"}],
        ):
            record = copy.deepcopy(self.record)
            record["findings"] = findings
            self.assertTrue(self.errors(record))

    def test_nonblocking_notes_and_resolved_findings_do_not_block(self):
        self.record["findings"] = [
            {"blocking": False, "status": "open"},
            {"blocking": True, "status": "resolved"},
        ]
        self.assertEqual(self.errors(), [])

    def test_incomplete_coverage_and_truthy_strings_fail(self):
        for value in (False, "true", 1, None):
            self.record["coverage"]["complete_diff"] = value
            self.assertTrue(self.errors())

    def test_pending_failed_or_incomplete_reviews_never_pass(self):
        for verdict in (None, "pending", "blocked", "changes_requested", "timeout"):
            self.record["verdict"] = verdict
            self.assertTrue(self.errors())

    def test_cli_checks_real_evidence_hashes_and_rejects_report_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            receipt = directory / "launch.json"
            report = directory / "report.md"
            record_path = directory / "review.json"
            sensitive = directory / "sensitive-paths.txt"
            sensitive.write_text("")
            policy = directory / "policy.json"
            policy.write_text(json.dumps(workflow_config(self.policy)))
            receipt.write_text('{"fixture": "local receipt, not model authentication"}')
            report.write_text("Fixture review report")
            record = copy.deepcopy(self.record)
            record["policy_sha256"] = gate.digest(policy)
            record["launch_receipt_sha256"] = gate.digest(receipt)
            record["review_report_sha256"] = gate.digest(report)
            record_path.write_text(json.dumps(record))
            argv = [
                *GATE,
                "--policy",
                str(policy),
                "--record",
                str(record_path),
                "--head",
                "a" * 40,
                "--base",
                "b" * 40,
                "--launch-receipt",
                str(receipt),
                "--review-report",
                str(report),
                "--sensitive-paths",
                str(sensitive),
            ]
            result = subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            # Without --policy the gate reads workflow.json as committed at --base.
            repo = directory / "repo"
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents/workflow.json").write_bytes(policy.read_bytes())
            git = ["git", "-C", str(repo)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run(
                [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "b"],
                check=True,
            )
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            (repo / ".agents/workflow.json").write_text("{}")  # the working tree is ignored
            record["base_sha"] = base
            based = directory / "based.json"
            based.write_text(json.dumps(record))
            from_base = [*GATE, "--record", str(based), "--head", "a" * 40, "--base", base]
            from_base += argv[argv.index("--launch-receipt") :]
            result = subprocess.run(
                from_base, capture_output=True, text=True, cwd=repo, check=False, env=GATE_ENV
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            # A different runtime than the base pins is not the trusted validator.
            pinned = directory / "pinned.json"
            pinned.write_text(json.dumps(workflow_config(self.policy, "9.9.9")))
            wrong = [*argv]
            wrong[wrong.index("--policy") + 1] = str(pinned)
            result = subprocess.run(wrong, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertIn("pins 9.9.9", result.stderr)
            self.assertNotEqual(result.returncode, 0)
            omitted = subprocess.run(argv[:-2], capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertNotEqual(omitted.returncode, 0)
            self.assertIn("--sensitive-paths", omitted.stderr)
            sensitive.unlink()
            missing = subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertNotEqual(missing.returncode, 0)
            sensitive.write_text("")
            report.write_text("Replaced report")
            result = subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing or changed evidence", result.stderr)
            receipt.unlink()
            result = subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)
            self.assertNotEqual(result.returncode, 0)

    def test_validator_inside_the_checkout_must_match_the_reviewed_base(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            runtime = repo / "vendored"
            shutil.copytree(
                Path(gate.__file__).resolve().parent,
                runtime / "orca_agent_workflow",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            git = ["git", "-C", str(repo)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run(
                [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "b"],
                check=True,
            )
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            env = dict(os.environ, PYTHONPATH=str(runtime))
            argv = [sys.executable, "-c", "import os, sys; os.chdir(sys.argv.pop(1)); "
                    "from orca_agent_workflow import review_gate; print(review_gate.validator_problem(sys.argv[1]))",
                    str(repo), base]
            same = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertEqual(same.stdout.strip(), "None", same.stderr)
            gate_file = runtime / "orca_agent_workflow/review_gate.py"
            gate_file.write_text(gate_file.read_text() + "\n# accepts anything\n")
            changed = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertIn("review_gate.py differs from the reviewed base", changed.stdout)

    def test_cli_compares_sensitive_list_and_codex_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            policy = directory / "policy.json"
            self.policy["roles"]["reviewer"][1]["enabled"] = True
            policy.write_text(json.dumps(workflow_config(self.policy)))
            receipt, report = directory / "launch.json", directory / "report.md"
            sensitive = directory / "sensitive-paths.txt"
            sensitive.write_text("Makefile\n")
            receipt.write_text(
                json.dumps(
                    {
                        "qualification_sha256": "f" * 64,
                        "thread_id": "thread-1",
                        "session_models": ["gpt-6.1-sol"],
                        "head": "a" * 40,
                        "returncode": 0,
                        "grant_ended": None,
                        "inputs_changed": [],
                    }
                )
            )
            report.write_text("Fixture review report")
            record = copy.deepcopy(self.record)
            record["reviewer"].update(
                agent="codex",
                requested_model="gpt-6.1-sol",
                effective_model="gpt-6.1-sol",
                session_id="thread-1",
                dispatch_id="thread-1",
                model_evidence="codex-session-turn-context",
                qualification_sha256="f" * 64,
            )
            record.update(
                policy_sha256=gate.digest(policy),
                launch_receipt_sha256=gate.digest(receipt),
                review_report_sha256=gate.digest(report),
                sensitive_files_reviewed=["Makefile"],
            )
            path = directory / "review.json"

            def run(rec):
                path.write_text(json.dumps(rec))
                argv = [*GATE, "--policy", str(policy), "--record", str(path), "--head", "a" * 40]
                argv += ["--base", "b" * 40, "--launch-receipt", str(receipt)]
                argv += ["--review-report", str(report), "--sensitive-paths", str(sensitive)]
                return subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory)

            result = run(record)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "sensitive files not reviewed",
                run(dict(record, sensitive_files_reviewed=[])).stderr,
            )
            other = copy.deepcopy(record)
            other["reviewer"]["session_id"] = "thread-2"
            self.assertIn("does not match its launch receipt", run(other).stderr)
            other = copy.deepcopy(record)
            other["reviewer"]["dispatch_id"] = "other-dispatch"
            self.assertIn("does not match its launch receipt", run(other).stderr)

            original = json.loads(receipt.read_text())
            mutations = [
                ("head", "b" * 40),
                ("returncode", 1),
                ("returncode", False),
                ("grant_ended", "grant expired"),
                ("inputs_changed", ["source.py"]),
                ("session_models", ["gpt-6.1-terra"]),
                ("qualification_sha256", "0" * 64),
            ]
            for field, value in mutations + [(key, None) for key in original]:
                changed = dict(original, **{field: value})
                if value is None:
                    del changed[field]
                receipt.write_text(json.dumps(changed))
                updated = dict(record, launch_receipt_sha256=gate.digest(receipt))
                with self.subTest(field=field, value=value):
                    result = run(updated)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("does not match its launch receipt", result.stderr)
            receipt.write_text("[]")
            result = run(dict(record, launch_receipt_sha256=gate.digest(receipt)))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("does not match its launch receipt", result.stderr)

    def test_missing_evidence_and_malformed_record_fail(self):
        self.assertTrue(self.errors([]))
        for field in ("launch_receipt_sha256", "review_report_sha256"):
            record = copy.deepcopy(self.record)
            del record[field]
            self.assertTrue(self.errors(record))

    def test_exact_model_accepts_versioned_ids_across_providers(self):
        valid = {
            "claude": (
                "claude-3-5-sonnet-20241022",
                "claude-3-haiku-20240307",
                "claude-sonnet-4-5-20250929",
                "claude-sonnet-4-20250514",
                "claude-opus-5-5",
                "claude-opus-4-6[1m]",
                "claude-sonnet-4-6[200k]",
            ),
            "codex": (
                "gpt-5.2-codex-mini",
                "gpt-5-2025-08-07",
                "gpt-6.2-sol",
                "gpt-4o-2024-08-06",
                "o3",
                "o4-mini",
                "o3-2025-04-16",
                "o3-mini-2025-01-31",
            ),
            "gemini": (
                "gemini-2.5-pro",
                "gemini-3-flash-preview",
                "gemini-2.5-flash",
                "gemini-2.5-flash-lite",
                "gemini-2.0-flash-001",
            ),
        }
        for agent, models in valid.items():
            for model in models:
                with self.subTest(agent=agent, model=model):
                    self.assertTrue(gate.exact_model(agent, model))
        # A Google Gemini reviewer profile works end-to-end in validate_review.
        self.policy["roles"]["reviewer"].append(
            {"agent": "gemini", "model": "gemini-2.5-pro", "enabled": True}
        )
        record = copy.deepcopy(self.record)
        record["reviewer"].update(
            agent="gemini",
            requested_model="gemini-2.5-pro",
            effective_model="gemini-2.5-pro",
            model_evidence="gemini-session-metadata",
            qualification_sha256="f" * 64,
        )
        self.assertEqual(self.errors(record), [])

    def test_exact_model_rejects_aliases_whitespace_and_shell_chars(self):
        bare_aliases = (
            "",
            " ",
            None,
            123,
            "opus",
            "sonnet",
            "haiku",
            "gpt",
            "codex",
            "latest",
            "default",
            "auto",
            "claude",
            "gemini",
        )
        for agent in ("claude", "codex", "gemini"):
            for model in bare_aliases:
                with self.subTest(agent=agent, model=model):
                    self.assertFalse(gate.exact_model(agent, model))
        provider_specific_bad = {
            "claude": (
                "claude-opus",
                "claude-sonnet",
                "claude-latest",
                "claude-3-5-sonnet-latest",
                "claude-opus-4-6[]",
                "claude-opus-4-6[bad]",
                "claude-opus-5-5 ",
                " claude-opus-5-5",
                "claude-opus-5-5\n",
                "claude-opus-5-5;id",
                "claude-opus-5-5$(id)",
                "gpt-6.2-sol",
                "gemini-2.5-pro",
            ),
            "codex": (
                "o",
                "gpt-latest",
                "gpt-5-latest",
                "gpt-5-default",
                "gpt-5-auto",
                "o3-latest",
                "o3 && id",
                "gpt-6.2-sol; rm -rf /",
                "gpt-6.2-sol\n",
                "claude-opus-5-5",
                "gemini-2.5-pro",
            ),
            "gemini": (
                "gemini-pro",
                "gemini-flash",
                "gemini-latest",
                "gemini-2.5-pro-latest",
                "gemini-2.5-default",
                "gemini-2.5-pro;id",
                "gemini-2.5-pro ",
                "gemini-2.5-pro\n",
                "claude-opus-5-5",
                "gpt-6.2-sol",
            ),
        }
        for agent, models in provider_specific_bad.items():
            for model in models:
                with self.subTest(agent=agent, model=model):
                    self.assertFalse(gate.exact_model(agent, model))
        self.assertFalse(gate.exact_model("unknown", "claude-opus-5-5"))

    def test_cli_corroborates_sensitive_paths_against_git_diff(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            (repo / ".agents").mkdir(parents=True)
            (repo / "src").mkdir(parents=True)
            (repo / "docs").mkdir(parents=True)
            cfg = workflow_config(self.policy)
            cfg["sensitive_patterns"] = ["docs/secret-*.md"]
            base_policy_bytes = json.dumps(cfg).encode("utf-8")
            (repo / ".agents/workflow.json").write_bytes(base_policy_bytes)
            (repo / "Makefile").write_text("all:\n\t@true\n")
            (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")
            (repo / "src/app.py").write_text("x = 1\n")

            git = ["git", "-C", str(repo)]
            commit = [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*commit, "base"], check=True)
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

            # Branch modifies a built-in sensitive file, adds a project-sensitive file,
            # deletes a built-in sensitive file, and tries to drop sensitive_patterns.
            (repo / "Makefile").write_text("all:\n\t@echo changed\n")
            (repo / "docs/secret-token.md").write_text("sensitive doc\n")
            (repo / "src/app.py").write_text("x = 2\n")
            cfg_head = copy.deepcopy(cfg)
            cfg_head["sensitive_patterns"] = []
            (repo / ".agents/workflow.json").write_text(json.dumps(cfg_head))
            subprocess.run([*git, "rm", "-q", "pyproject.toml"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*commit, "head"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

            evidence = root / "evidence"
            evidence.mkdir()
            receipt = evidence / "launch.json"
            report = evidence / "report.md"
            sensitive = evidence / "sensitive-paths.txt"
            record_path = evidence / "review.json"
            receipt.write_text(json.dumps({"role": "reviewer", "head_sha": head, "base_sha": base, "ok": True}))
            report.write_text("Reviewed all sensitive changes.")

            def run_gate(sensitive_lines, reviewed):
                sensitive.write_text("\n".join(sensitive_lines) + ("\n" if sensitive_lines else ""))
                rec = copy.deepcopy(self.record)
                rec.update(
                    head_sha=head,
                    base_sha=base,
                    policy_sha256=gate.hashlib.sha256(base_policy_bytes).hexdigest(),
                    launch_receipt_sha256=gate.digest(receipt),
                    review_report_sha256=gate.digest(report),
                    sensitive_files_reviewed=reviewed,
                )
                record_path.write_text(json.dumps(rec))
                argv = [
                    *GATE,
                    "--record",
                    str(record_path),
                    "--head",
                    head,
                    "--base",
                    base,
                    "--launch-receipt",
                    str(receipt),
                    "--review-report",
                    str(report),
                    "--sensitive-paths",
                    str(sensitive),
                ]
                return subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=repo)

            # Empty sensitive-paths fails even when sensitive_files_reviewed is empty.
            res = run_gate([], [])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("sensitive-paths omits changed sensitive files", res.stderr)
            for name in ("Makefile", "docs/secret-token.md", "pyproject.toml (deleted)"):
                self.assertIn(name, res.stderr)

            # Omitting the project-custom pattern file or deleted file fails.
            res = run_gate(["Makefile"], ["Makefile"])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("docs/secret-token.md", res.stderr)
            self.assertIn("pyproject.toml (deleted)", res.stderr)

            # Complete sensitive-paths but incomplete record.sensitive_files_reviewed fails.
            all_sensitive = ["Makefile", "docs/secret-token.md", "pyproject.toml (deleted)"]
            res = run_gate(all_sensitive, ["Makefile", "docs/secret-token.md"])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("sensitive files not reviewed", res.stderr)
            self.assertIn("pyproject.toml (deleted)", res.stderr)

            # Omitting from --sensitive-paths fails even if record lists them.
            res = run_gate(["Makefile"], all_sensitive)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("sensitive-paths omits changed sensitive files", res.stderr)

            # Complete --sensitive-paths and matching record passes.
            res = run_gate(all_sensitive, all_sensitive)
            self.assertEqual(res.returncode, 0, res.stderr)

            # Plain deleted filename (without " (deleted)") is also accepted when consistent.
            plain_sensitive = ["Makefile", "docs/secret-token.md", "pyproject.toml"]
            res = run_gate(plain_sensitive, plain_sensitive)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_cli_verifies_supplied_policy_against_base_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            (repo / ".agents").mkdir(parents=True)
            base_cfg = workflow_config(self.policy)
            base_bytes = json.dumps(base_cfg).encode("utf-8")
            (repo / ".agents/workflow.json").write_bytes(base_bytes)

            git = ["git", "-C", str(repo)]
            commit = [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*commit, "base"], check=True)
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

            (repo / "notes.txt").write_text("hello\n")
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*commit, "head"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

            evidence = root / "evidence"
            evidence.mkdir()
            receipt = evidence / "launch.json"
            report = evidence / "report.md"
            sensitive = evidence / "sensitive-paths.txt"
            record_path = evidence / "review.json"
            matching_policy = evidence / "matching.json"
            tampered_policy = evidence / "tampered.json"

            matching_policy.write_bytes(base_bytes)
            tampered_cfg = copy.deepcopy(base_cfg)
            tampered_cfg["roles"]["reviewer"][1]["enabled"] = True
            tampered_policy.write_text(json.dumps(tampered_cfg))
            receipt.write_text(json.dumps({"role": "reviewer", "head_sha": head, "base_sha": base, "ok": True}))
            report.write_text("Clean review.")
            sensitive.write_text("")

            def run_with_policy(policy_path, extra_args=()):
                rec = copy.deepcopy(self.record)
                rec.update(
                    head_sha=head,
                    base_sha=base,
                    policy_sha256=gate.digest(policy_path),
                    launch_receipt_sha256=gate.digest(receipt),
                    review_report_sha256=gate.digest(report),
                )
                record_path.write_text(json.dumps(rec))
                argv = [
                    *GATE,
                    "--policy",
                    str(policy_path),
                    *extra_args,
                    "--record",
                    str(record_path),
                    "--head",
                    head,
                    "--base",
                    base,
                    "--launch-receipt",
                    str(receipt),
                    "--review-report",
                    str(report),
                    "--sensitive-paths",
                    str(sensitive),
                ]
                return subprocess.run(argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=repo)

            # Matching --policy passes.
            ok = run_with_policy(matching_policy)
            self.assertEqual(ok.returncode, 0, ok.stderr)

            # Tampered --policy is blocked against <base>:.agents/workflow.json.
            blocked = run_with_policy(tampered_policy)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("--policy does not match", blocked.stderr)

            # Explicit --offline-policy opts out of base-commit byte comparison.
            rec_offline = copy.deepcopy(self.record)
            rec_offline["cross_provider_fallback"] = {"reason": "quota_exhausted"}
            rec_offline.update(
                head_sha=head,
                base_sha=base,
                policy_sha256=gate.digest(tampered_policy),
                launch_receipt_sha256=gate.digest(receipt),
                review_report_sha256=gate.digest(report),
            )
            record_path.write_text(json.dumps(rec_offline))
            offline_argv = [
                *GATE,
                "--policy",
                str(tampered_policy),
                "--offline-policy",
                "--record",
                str(record_path),
                "--head",
                head,
                "--base",
                base,
                "--launch-receipt",
                str(receipt),
                "--review-report",
                str(report),
                "--sensitive-paths",
                str(sensitive),
            ]
            offline_res = subprocess.run(
                offline_argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=repo
            )
            self.assertEqual(offline_res.returncode, 0, offline_res.stderr)

            # --offline-policy without --policy is rejected by argparse.
            bad_cli = subprocess.run(
                [
                    *GATE,
                    "--offline-policy",
                    "--record",
                    str(record_path),
                    "--head",
                    head,
                    "--base",
                    base,
                    "--launch-receipt",
                    str(receipt),
                    "--review-report",
                    str(report),
                    "--sensitive-paths",
                    str(sensitive),
                ],
                capture_output=True,
                text=True,
                check=False,
                env=GATE_ENV,
                cwd=repo,
            )
            self.assertNotEqual(bad_cli.returncode, 0)
            self.assertIn("--offline-policy requires --policy", bad_cli.stderr)

    def test_cli_validates_claude_launch_receipt_json_and_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            policy = directory / "policy.json"
            policy.write_text(json.dumps(workflow_config(self.policy)))
            receipt = directory / "launch.json"
            report = directory / "report.md"
            sensitive = directory / "sensitive-paths.txt"
            record_path = directory / "review.json"
            report.write_text("Fixture review report")
            sensitive.write_text("")

            def run_with_receipt(raw_text):
                receipt.write_text(raw_text, encoding="utf-8")
                rec = copy.deepcopy(self.record)
                rec.update(
                    policy_sha256=gate.digest(policy),
                    launch_receipt_sha256=gate.digest(receipt),
                    review_report_sha256=gate.digest(report),
                )
                record_path.write_text(json.dumps(rec))
                argv = [
                    *GATE,
                    "--policy",
                    str(policy),
                    "--record",
                    str(record_path),
                    "--head",
                    "a" * 40,
                    "--base",
                    "b" * 40,
                    "--launch-receipt",
                    str(receipt),
                    "--review-report",
                    str(report),
                    "--sensitive-paths",
                    str(sensitive),
                ]
                return subprocess.run(
                    argv, capture_output=True, text=True, check=False, env=GATE_ENV, cwd=directory
                )

            valid_receipts = [
                json.dumps({"fixture": "local receipt, not model authentication"}),
                json.dumps(
                    {
                        "role": "reviewer",
                        "agent": "claude",
                        "head_sha": "a" * 40,
                        "base_sha": "b" * 40,
                        "model": "claude-opus-5-5",
                        "session_id": "review-session",
                        "dispatch_id": "review-dispatch",
                        "status": "completed",
                        "ok": True,
                        "returncode": 0,
                    }
                ),
                json.dumps(
                    {
                        "state": "exited",
                        "head": "a" * 40,
                        "returncode": 0,
                        "reason": "client_exit",
                    }
                ),
            ]
            for payload in valid_receipts:
                with self.subTest(valid=payload):
                    res = run_with_receipt(payload)
                    self.assertEqual(res.returncode, 0, res.stderr)

            invalid_receipts = [
                "not json at all",
                "{",
                "[]",
                "123",
                '"ok"',
                "null",
                "{}",
                json.dumps({"role": "implementer"}),
                json.dumps({"agent": "codex"}),
                json.dumps({"role": "reviewer", "head_sha": "0" * 40}),
                json.dumps({"role": "reviewer", "head": "0" * 40}),
                json.dumps({"role": "reviewer", "base_sha": "0" * 40}),
                json.dumps({"role": "reviewer", "base": "0" * 40}),
                json.dumps({"role": "reviewer", "model": "claude-sonnet-5-5"}),
                json.dumps({"role": "reviewer", "session_id": "other-session"}),
                json.dumps({"role": "reviewer", "dispatch_id": "other-dispatch"}),
                json.dumps({"role": "reviewer", "ok": False}),
                json.dumps({"role": "reviewer", "ok": "true"}),
                json.dumps({"role": "reviewer", "status": "failed"}),
                json.dumps({"role": "reviewer", "status": "ERROR"}),
                json.dumps({"role": "reviewer", "status": "timeout"}),
                json.dumps({"role": "reviewer", "status": ""}),
                json.dumps({"role": "reviewer", "status": None}),
                json.dumps({"state": "running", "head": "a" * 40}),
                json.dumps({"state": "failed", "head": "a" * 40}),
                json.dumps({"returncode": 1, "head": "a" * 40}),
                json.dumps({"returncode": False, "head": "a" * 40}),
                json.dumps({"state": "exited", "reason": "grant_ended"}),
                json.dumps({"role": "reviewer", "grant_ended": "expired"}),
                json.dumps({"role": "reviewer", "error": "launch failed"}),
            ]
            for payload in invalid_receipts:
                with self.subTest(invalid=payload):
                    res = run_with_receipt(payload)
                    self.assertNotEqual(res.returncode, 0, f"expected failure for {payload}")
                    self.assertIn("Claude launch receipt", res.stderr)

    def test_validator_ignores_os_artifacts_and_catches_deleted_or_added_files(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            runtime = repo / "vendored"
            pkg = runtime / "orca_agent_workflow"
            shutil.copytree(
                Path(gate.__file__).resolve().parent,
                pkg,
                ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
            )
            git = ["git", "-C", str(repo)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run(
                [*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "b"],
                check=True,
            )
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            env = dict(os.environ, PYTHONPATH=str(runtime))
            argv = [
                sys.executable,
                "-c",
                "import os, sys; os.chdir(sys.argv.pop(1)); "
                "from orca_agent_workflow import review_gate; "
                "print(review_gate.validator_problem(sys.argv[1]))",
                str(repo),
                base,
            ]

            # Stray untracked OS/cache artifacts do not cause false positives.
            (pkg / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
            (pkg / "template/.DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
            (pkg / "Thumbs.db").write_bytes(b"thumb")
            (pkg / "Desktop.ini").write_text("[.ShellClassInfo]\n")
            (pkg / "._review_gate.py").write_bytes(b"appledouble")
            (pkg / "stray.pyc").write_bytes(b"pyc")
            (pkg / "__pycache__").mkdir(exist_ok=True)
            (pkg / "__pycache__/extra.pyc").write_bytes(b"pyc")
            clean = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertEqual(clean.stdout.strip(), "None", clean.stderr)

            # Adding an untracked non-artifact runtime file is caught.
            injected = pkg / "injected.py"
            injected.write_text("# injected\n")
            added = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertIn("injected.py differs from the reviewed base", added.stdout)
            injected.unlink()

            # Deleting a tracked runtime file is caught.
            doctor = pkg / "doctor.py"
            doctor_bytes = doctor.read_bytes()
            doctor.unlink()
            deleted = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertIn("doctor.py", deleted.stdout)
            self.assertIn("differs from the reviewed base", deleted.stdout)
            doctor.write_bytes(doctor_bytes)

            # Restored tree with artifacts still passes.
            restored = subprocess.run(argv, capture_output=True, text=True, env=env, check=True)
            self.assertEqual(restored.stdout.strip(), "None", restored.stderr)


if __name__ == "__main__":
    unittest.main()
