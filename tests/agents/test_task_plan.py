"""Spec-to-manifest planning in a real throwaway Git repository; no providers."""

import os
import json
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
from orca_agent_workflow import task_plan

SPEC = """---
status: approved
---
# Example

## Sensitive files
- `pyproject.toml`: the task adds a dependency.

```agent-task
{
  "tier": "full",
  "implementer": {
    "read": ["docs/guide.md"],
    "write": ["docs/new.md", "pyproject.toml"],
    "sensitive": ["pyproject.toml"]
  },
  "review": {"read": ["docs/guide.md"]}
}
```
"""


class TaskPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        files = {
            "AGENTS.md": "# Contract\n",
            "CLAUDE.md": "@AGENTS.md\n",
            ".agents/skills/review-pr/SKILL.md": "review\n",
            ".agents/skills/review-pr/references/reviewer.md": "reviewer\n",
            ".agents/docs/roles/implementer.md": "implementer\n",
            "docs/guide.md": "guide\n",
            "pyproject.toml": "[project]\n",
            "specs/example.md": SPEC,
            ".gitignore": ".tmp/\n",
            ".agents/workflow.json": json.dumps(
                {
                    "version": 1,
                    "runtime": {"package": "orca-agent-workflow", "version": "0.0.0"},
                    "project": {"name": "Example", "repository": "example/app"},
                    "roles": {},
                    "sensitive_patterns": ["docs/secret-*.md"],
                }
            ),
        }
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True)

    def test_implementer_manifest_and_brief_list_every_path(self):
        block = task_plan.load_block(self.root / "specs/example.md")
        with self.assertRaisesRegex(ValueError, "origin/HEAD"):
            task_plan.plan_implementer(self.root, "specs/example.md", block, 1)
        out = task_plan.plan_implementer(self.root, "specs/example.md", block, 1, self.base)
        data = json.loads((out / "scope.json").read_text())
        # The trusted policy and project patterns come from the named reviewed commit.
        self.assertEqual(data["policy_base"], self.base)
        self.assertEqual(data["sensitive_extra"], ["docs/secret-*.md"])
        self.assertEqual(
            data["read"],
            ["AGENTS.md", "specs/example.md", ".agents/docs/roles/implementer.md", "docs/guide.md"],
        )
        self.assertEqual(data["write"], ["docs/new.md", "pyproject.toml"])
        self.assertEqual(data["sensitive"], ["pyproject.toml"])
        brief = (out / "brief.md").read_text()
        self.assertIn("existing ones are readable too", brief)
        for path in data["read"] + data["write"]:
            self.assertIn(f"`{path}`", brief)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def commit(self, message="x"):
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", message)

    def test_spec_must_be_approved_and_committed(self):
        spec = self.root / "specs/example.md"
        block = task_plan.load_block(spec)
        spec.write_text(SPEC.replace("status: approved", "status: draft"))
        self.commit()
        with self.assertRaisesRegex(ValueError, "status approved"):
            task_plan.plan_implementer(self.root, "specs/example.md", block, 1, self.base)
        spec.write_text(SPEC + "\nUncommitted edit.\n")
        with self.assertRaisesRegex(ValueError, "Commit the approved spec"):
            task_plan.plan_implementer(self.root, "specs/example.md", block, 1, self.base)

    def test_malformed_blocks_are_refused(self):
        spec = self.root / "specs/bad.md"
        for bad, message in (
            (SPEC.replace('"write":', '"writes":'), "exactly read, write and sensitive"),
            (SPEC.replace('"tier": "full"', '"tier": "huge"'), "tier light or full"),
            (SPEC.replace('"tier": "full"', '"tier": "light"'), "require tier full"),
            (SPEC.replace("- `pyproject.toml`: the task", "- The task"), "Name each sensitive"),
            (SPEC.replace('"review": {"read":', '"review": {"reads":'), "review needs exactly"),
            (SPEC.replace('"tier": "full",', '"tier": "full", "extra": 1,'), "keys are"),
        ):
            spec.write_text(bad)
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                task_plan.load_block(spec)

    def test_unmarked_sensitive_write_is_refused_at_planning(self):
        spec = self.root / "specs/example.md"
        spec.write_text(SPEC.replace('"sensitive": ["pyproject.toml"]', '"sensitive": []'))
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", "x")
        block = task_plan.load_block(spec)
        with self.assertRaisesRegex(ValueError, "not marked"):
            task_plan.plan_implementer(self.root, "specs/example.md", block, 1, self.base)

    def test_deleted_sensitive_files_are_flagged_for_review(self):
        self.git("rm", "-q", "pyproject.toml")
        self.commit("delete")
        block = task_plan.load_block(self.root / "specs/example.md")
        task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, self.base)
        head = self.git("rev-parse", "HEAD").strip()
        listed = (self.root / f".tmp/agent-reviews/{head}/sensitive-paths.txt").read_text()
        self.assertIn("pyproject.toml (deleted)", listed)

    def test_reviewer_evidence_and_brief_cover_the_change(self):
        (self.root / "docs/new.md").write_text("new\n")
        (self.root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        self.git("add", ".")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "change")
        block = task_plan.load_block(self.root / "specs/example.md")
        out = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, self.base)
        data = json.loads((out / "scope.json").read_text())
        head = self.git("rev-parse", "HEAD").strip()
        evidence = f".tmp/agent-reviews/{head}"
        for path in (
            "docs/new.md",
            "pyproject.toml",
            f"{evidence}/full.diff",
            f"{evidence}/base-AGENTS.md",
            f"{evidence}/sensitive-paths.txt",
        ):
            self.assertIn(path, data["read"])
        self.assertEqual(data["write"], [])
        brief = (out / "brief.md").read_text()
        self.assertIn("Sensitive files changed", brief)
        self.assertIn("- `pyproject.toml`", brief.split("Readable paths:")[0])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_spec_without_exactly_one_block_is_refused(self):
        spec = self.root / "specs/none.md"
        spec.write_text("# No block\n")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            task_plan.load_block(spec)
        spec.write_text(SPEC + SPEC.split("# Example")[1])
        with self.assertRaisesRegex(ValueError, "exactly one"):
            task_plan.load_block(spec)

    def test_reviewer_handles_binary_and_non_utf8_diffs(self):
        (self.root / "assets").mkdir()
        # Real PNG signature + NUL bytes + invalid UTF-8 bytes
        (self.root / "assets/logo.png").write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80\x81\x00\x00"
        )
        # Non-UTF-8 text without NUL bytes so Git treats it as text
        (self.root / "docs/latin1.txt").write_bytes(b"caf\xe9\n")
        self.git("add", ".")
        self.commit("binary and latin1")
        block = task_plan.load_block(self.root / "specs/example.md")
        out = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, self.base)
        head = self.git("rev-parse", "HEAD").strip()
        evidence = self.root / ".tmp/agent-reviews" / head
        diff = (evidence / "full.diff").read_text(encoding="utf-8")
        self.assertIn("Binary files /dev/null and b/assets/logo.png differ", diff)
        self.assertIn("+caf\ufffd", diff)
        changed_paths = (evidence / "changed-paths.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("assets/logo.png", changed_paths)
        self.assertIn("docs/latin1.txt", changed_paths)
        data = json.loads((out / "scope.json").read_text(encoding="utf-8"))
        self.assertIn("assets/logo.png", data["read"])
        self.assertIn("docs/latin1.txt", data["read"])

    def test_reviewer_handles_missing_base_agents_md(self):
        self.git("rm", "-q", "AGENTS.md")
        self.commit("without agents")
        adoption_base = self.git("rev-parse", "HEAD").strip()
        (self.root / "AGENTS.md").write_text("# Contract\n", encoding="utf-8")
        (self.root / "docs/new.md").write_text("adopted\n", encoding="utf-8")
        self.git("add", ".")
        self.commit("adopt agents")
        block = task_plan.load_block(self.root / "specs/example.md")
        out = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, adoption_base)
        head = self.git("rev-parse", "HEAD").strip()
        base_agents = (
            self.root / ".tmp/agent-reviews" / head / "base-AGENTS.md"
        ).read_text(encoding="utf-8")
        self.assertEqual(base_agents, f"(AGENTS.md absent at base {adoption_base})\n")
        data = json.loads((out / "scope.json").read_text(encoding="utf-8"))
        self.assertIn(f".tmp/agent-reviews/{head}/base-AGENTS.md", data["read"])

    def test_reviewer_excludes_prior_reports_and_allows_coordinator_checks(self):
        (self.root / "docs/new.md").write_text("new\n", encoding="utf-8")
        self.git("add", ".")
        self.commit("change")
        head = self.git("rev-parse", "HEAD").strip()
        evidence = self.root / ".tmp/agent-reviews" / head
        evidence.mkdir(parents=True, exist_ok=True)
        for stale in ("report.md", "review.json", "launch.json", "old-notes.txt"):
            (evidence / stale).write_text("stale prior review output\n", encoding="utf-8")
        block = task_plan.load_block(self.root / "specs/example.md")
        out = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, self.base)
        data = json.loads((out / "scope.json").read_text(encoding="utf-8"))
        brief = (out / "brief.md").read_text(encoding="utf-8")
        rel = f".tmp/agent-reviews/{head}"
        review_reads = [p for p in data["read"] if p.startswith(f"{rel}/")]
        self.assertEqual(
            review_reads,
            [
                f"{rel}/base-AGENTS.md",
                f"{rel}/changed-paths.txt",
                f"{rel}/full.diff",
                f"{rel}/sensitive-paths.txt",
            ],
        )
        for stale in ("report.md", "review.json", "launch.json", "old-notes.txt"):
            self.assertNotIn(f"{rel}/{stale}", data["read"])
            self.assertNotIn(f"{rel}/{stale}", brief)

        # Pre-existing coordinator-checks.md is included explicitly.
        (evidence / "coordinator-checks.md").write_text("tests: PASS\n", encoding="utf-8")
        out2 = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, self.base)
        data2 = json.loads((out2 / "scope.json").read_text(encoding="utf-8"))
        self.assertIn(f"{rel}/coordinator-checks.md", data2["read"])
        self.assertNotIn(f"{rel}/report.md", data2["read"])

        # Explicitly supplied coordinator_checks path copies into evidence and is included.
        (evidence / "coordinator-checks.md").unlink()
        supplied = self.root / ".tmp/checks-source.md"
        supplied.write_text("gate: PASS\n", encoding="utf-8")
        out3 = task_plan.plan_reviewer(
            self.root, "specs/example.md", block, 1, self.base, coordinator_checks=supplied
        )
        data3 = json.loads((out3 / "scope.json").read_text(encoding="utf-8"))
        self.assertIn(f"{rel}/coordinator-checks.md", data3["read"])
        self.assertEqual((evidence / "coordinator-checks.md").read_text(encoding="utf-8"), "gate: PASS\n")
        self.assertNotIn(f"{rel}/review.json", data3["read"])

    def test_frontmatter_status_strict_matching_and_quotes(self):
        spec = self.root / "specs/example.md"
        body = SPEC.split("---\n", 2)[2]
        self.git("config", "core.autocrlf", "false")

        for valid in (
            '---\nstatus: approved\n---\n' + body,
            '---\nstatus: "approved"\n---\n' + body,
            "---\nstatus: 'approved'\n---\n" + body,
            '---\nstatus: "implemented"\n---\n' + body,
            "---\nstatus: 'implemented'\n---\n" + body,
            '---\ntitle: Quoted\nstatus: "approved" # signed off\n---\n' + body,
            '---\r\nstatus: "approved"\r\n---\r\n' + body,
        ):
            with self.subTest(valid=valid.splitlines()[:3]):
                spec.write_bytes(valid.encode("utf-8"))
                self.git("add", "specs/example.md")
                if self.git("diff", "--cached", "--name-only").strip():
                    self.commit("valid status")
                task_plan.require_approved(self.root, "specs/example.md")

        for invalid in (
            # Body-only status without frontmatter
            "# No frontmatter\nstatus: approved\n" + body,
            # Frontmatter draft + body approved
            "---\nstatus: draft\n---\nstatus: approved\n" + body,
            # Frontmatter without status + body approved
            "---\ntitle: Missing\n---\nstatus: approved\n" + body,
            # Leading blank line before frontmatter
            "\n---\nstatus: approved\n---\n" + body,
            # Unclosed frontmatter
            "---\nstatus: approved\n" + body,
            # Indented nested status key
            "---\nmeta:\n  status: approved\n---\n" + body,
            # Mismatched quotes
            '---\nstatus: "approved\'\n---\n' + body,
            "---\nstatus: 'approved\"\n---\n" + body,
            # Trailing unquoted junk
            "---\nstatus: approved draft\n---\n" + body,
            # Duplicate conflicting status lines
            "---\nstatus: draft\nstatus: approved\n---\n" + body,
        ):
            with self.subTest(invalid=invalid.splitlines()[:4]):
                spec.write_text(invalid, encoding="utf-8")
                if self.git("status", "--porcelain"):
                    self.commit("invalid status")
                with self.assertRaisesRegex(ValueError, "status approved"):
                    task_plan.require_approved(self.root, "specs/example.md")

    def test_reviewer_skips_deleted_symlinks_and_submodules_from_read_scope(self):
        # Establish a base containing a file we will delete and one we will replace with a symlink.
        (self.root / "docs/obsolete.md").write_text("old\n", encoding="utf-8")
        (self.root / "docs/replaced.md").write_text("regular\n", encoding="utf-8")
        self.git("add", ".")
        self.commit("prepare base")
        base = self.git("rev-parse", "HEAD").strip()

        # 1. Regular file
        (self.root / "docs/new.md").write_text("new\n", encoding="utf-8")
        # 2. Deleted file
        self.git("rm", "-q", "docs/obsolete.md")
        # 3. Git submodule (gitlink mode 160000 + directory on disk)
        (self.root / "vendor/sub").mkdir(parents=True)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor/sub")
        # 4. Symlinks (real OS symlinks when supported; git mode 120000 fallback otherwise)
        has_os_symlink = True
        try:
            os.symlink("guide.md", self.root / "docs/link.md")
            os.symlink("does-not-exist.md", self.root / "docs/broken.md")
            (self.root / "docs/replaced.md").unlink()
            os.symlink("guide.md", self.root / "docs/replaced.md")
            self.git("add", "docs/new.md", "docs/link.md", "docs/broken.md", "docs/replaced.md")
        except (OSError, NotImplementedError):
            has_os_symlink = False
            self.git("add", "docs/new.md")
            target_sha = subprocess.check_output(
                ["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                input="guide.md",
                text=True,
            ).strip()
            self.git("update-index", "--add", "--cacheinfo", f"120000,{target_sha},docs/link.md")
            self.git("update-index", "--cacheinfo", f"120000,{target_sha},docs/replaced.md")
            (self.root / "docs/link.md").write_text("guide.md", encoding="utf-8")
            (self.root / "docs/replaced.md").write_text("guide.md", encoding="utf-8")
        self.commit("mixed path types")

        block = task_plan.load_block(self.root / "specs/example.md")
        out = task_plan.plan_reviewer(self.root, "specs/example.md", block, 1, base)
        head = self.git("rev-parse", "HEAD").strip()
        evidence = self.root / ".tmp/agent-reviews" / head
        data = json.loads((out / "scope.json").read_text(encoding="utf-8"))
        changed_paths = (evidence / "changed-paths.txt").read_text(encoding="utf-8").splitlines()
        diff = (evidence / "full.diff").read_text(encoding="utf-8")

        self.assertIn("docs/new.md", data["read"])
        skipped = ["docs/obsolete.md", "vendor/sub", "docs/link.md", "docs/replaced.md"]
        if has_os_symlink:
            skipped.append("docs/broken.md")
        for path in skipped:
            self.assertNotIn(path, data["read"])
            self.assertIn(path, changed_paths)
            self.assertIn(path, diff)

    def test_existing_file_list_spec_defaults_to_file_broker(self):
        block = task_plan.load_block(self.root / "specs/example.md")
        self.assertEqual(block["confinement"], "file-broker")
        out = task_plan.plan_implementer(self.root, "specs/example.md", block, 1, self.base)
        data = json.loads((out / "scope.json").read_text(encoding="utf-8"))
        self.assertEqual(data["confinement"], "file-broker")
        self.assertTrue(data["intent"]["has_file_scope"])
        self.assertEqual(data["intent"]["title"], "Example")
        brief = (out / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Confinement: file-broker", brief)
        self.assertIn("existing ones are readable too", brief)

    def test_parse_intent_spec_extracts_sections_and_variants(self):
        intent_spec = """---
title: "Retry HTTP client safely"
status: approved
---
# Fallback Heading

## Goal
Add bounded exponential backoff for transient 5xx responses.

## Non-negotiable invariants
- Never retry non-idempotent POST requests without an idempotency key.
- Keep default timeout under 10 seconds.

## Acceptance criteria
- [x] Retries 502/503 up to 3 times with jitter.
- [ ] Surfaces original status code on final failure.

## Out of scope
- Changing authentication headers
- Rewriting connection pooling
"""
        spec_path = self.root / "specs/intent.md"
        spec_path.write_text(intent_spec, encoding="utf-8")
        parsed = task_plan.parse_intent_spec(spec_path)
        self.assertEqual(parsed["title"], "Retry HTTP client safely")
        self.assertEqual(
            parsed["goal"],
            "Add bounded exponential backoff for transient 5xx responses.",
        )
        self.assertEqual(
            parsed["invariants"],
            [
                "Never retry non-idempotent POST requests without an idempotency key.",
                "Keep default timeout under 10 seconds.",
            ],
        )
        self.assertEqual(
            parsed["acceptance"],
            [
                "Retries 502/503 up to 3 times with jitter.",
                "Surfaces original status code on final failure.",
            ],
        )
        self.assertEqual(
            parsed["out_of_scope"],
            ["Changing authentication headers", "Rewriting connection pooling"],
        )
        self.assertFalse(parsed["has_file_scope"])

        # Legacy ## Goal and acceptance + # Heading fallback when frontmatter has no title.
        legacy_spec = """---
status: approved
---
# Legacy Title

## Goal and acceptance
Preserve CLI output format for existing callers.

- Output stays valid JSON.
- Exit code is 0 on success.
"""
        legacy_path = self.root / "specs/legacy.md"
        legacy_path.write_text(legacy_spec, encoding="utf-8")
        legacy_parsed = task_plan.parse_intent_spec(legacy_path)
        self.assertEqual(legacy_parsed["title"], "Legacy Title")
        self.assertEqual(
            legacy_parsed["goal"], "Preserve CLI output format for existing callers."
        )
        self.assertEqual(
            legacy_parsed["acceptance"],
            ["Output stays valid JSON.", "Exit code is 0 on success."],
        )
        self.assertEqual(legacy_parsed["invariants"], [])
        self.assertEqual(legacy_parsed["out_of_scope"], [])
        self.assertFalse(legacy_parsed["has_file_scope"])

    def test_lightweight_intent_spec_without_agent_task_block_works_end_to_end(self):
        intent_spec = """---
title: Lightweight intent spec
status: approved
---
# Lightweight intent spec

## Goal
Add a pure helper for computing checksums.

## Invariants
- Never mutate caller-supplied byte buffers.
- Keep Python 3.11+ stdlib-only compatibility.

## Acceptance criteria
- Helper returns lowercase hex SHA-256 digests.
- Unit tests cover empty and multi-chunk payloads.

## Out of scope
- CLI flag changes
"""
        spec_path = self.root / "specs/lightweight.md"
        spec_path.write_text(intent_spec, encoding="utf-8")
        self.git("add", "specs/lightweight.md")
        self.commit("add lightweight spec")

        # load_block(required=True) keeps strict backward compatibility.
        with self.assertRaisesRegex(ValueError, "exactly one"):
            task_plan.load_block(spec_path)

        # load_block(required=False) synthesizes a clean sandbox default.
        block = task_plan.load_block(spec_path, required=False)
        self.assertEqual(
            block,
            {
                "tier": "light",
                "confinement": "sandbox",
                "implementer": {"read": [], "write": [], "sensitive": []},
                "review": {"read": []},
            },
        )

        # plan_implementer defaults to sandbox and embeds intent & invariants in manifest & brief.
        impl_out = task_plan.plan_implementer(
            self.root, "specs/lightweight.md", block, 1, self.base
        )
        impl_data = json.loads((impl_out / "scope.json").read_text(encoding="utf-8"))
        self.assertEqual(impl_data["confinement"], "sandbox")
        self.assertEqual(impl_data["write"], [])
        self.assertEqual(impl_data["intent"]["title"], "Lightweight intent spec")
        self.assertEqual(
            impl_data["intent"]["invariants"],
            [
                "Never mutate caller-supplied byte buffers.",
                "Keep Python 3.11+ stdlib-only compatibility.",
            ],
        )
        self.assertFalse(impl_data["intent"]["has_file_scope"])
        impl_brief = (impl_out / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Confinement: sandbox", impl_brief)
        self.assertIn("Never mutate caller-supplied byte buffers.", impl_brief)
        self.assertIn("Helper returns lowercase hex SHA-256 digests.", impl_brief)
        self.assertIn("CLI flag changes", impl_brief)

        # Simulate implementation commit and run plan_reviewer with no agent-task block.
        (self.root / "docs/checksum.md").write_text("checksum helper\n", encoding="utf-8")
        self.git("add", "docs/checksum.md")
        self.commit("implement checksum")

        rev_out = task_plan.plan_reviewer(
            self.root, "specs/lightweight.md", None, 1, self.base
        )
        rev_data = json.loads((rev_out / "scope.json").read_text(encoding="utf-8"))
        self.assertEqual(rev_data["confinement"], "sandbox")
        self.assertEqual(
            rev_data["intent"]["invariants"],
            [
                "Never mutate caller-supplied byte buffers.",
                "Keep Python 3.11+ stdlib-only compatibility.",
            ],
        )
        self.assertIn("docs/checksum.md", rev_data["read"])
        rev_brief = (rev_out / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Audit the diff directly against every spec invariant", rev_brief)
        self.assertIn("Never mutate caller-supplied byte buffers.", rev_brief)
        self.assertIn("Helper returns lowercase hex SHA-256 digests.", rev_brief)

    def test_cli_confinement_auto_and_explicit_override(self):
        intent_spec = """---
title: CLI confinement test
status: approved
---
## Goal
Verify CLI confinement flag.

## Invariants
- Preserve deterministic output.
"""
        (self.root / "specs/cli-intent.md").write_text(intent_spec, encoding="utf-8")
        self.git("add", "specs/cli-intent.md")
        self.commit("add cli intent spec")

        runtime_src = os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(
            Path(__file__).resolve().parents[2] / "src"
        )
        cli_env = {**os.environ, "PYTHONPATH": runtime_src}

        # 1. Lightweight spec defaults to sandbox via CLI.
        out_buf = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow.task_plan",
                "--spec",
                "specs/cli-intent.md",
                "--role",
                "implementer",
                "--base",
                self.base,
            ],
            cwd=self.root,
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(out_buf.returncode, 0, out_buf.stderr)
        payload = json.loads(out_buf.stdout)
        self.assertEqual(payload["confinement"], "sandbox")
        manifest = json.loads(Path(payload["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["confinement"], "sandbox")

        # 2. Explicit --confinement sandbox overrides a file-list spec.
        override_buf = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow.task_plan",
                "--spec",
                "specs/example.md",
                "--role",
                "implementer",
                "--base",
                self.base,
                "--confinement",
                "sandbox",
            ],
            cwd=self.root,
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(override_buf.returncode, 0, override_buf.stderr)
        override_payload = json.loads(override_buf.stdout)
        self.assertEqual(override_payload["confinement"], "sandbox")

        # 3. File-list spec without --confinement defaults to file-broker.
        default_buf = subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow.task_plan",
                "--spec",
                "specs/example.md",
                "--role",
                "implementer",
                "--base",
                self.base,
            ],
            cwd=self.root,
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(default_buf.returncode, 0, default_buf.stderr)
        default_payload = json.loads(default_buf.stdout)
        self.assertEqual(default_payload["confinement"], "file-broker")


if __name__ == "__main__":
    unittest.main()
