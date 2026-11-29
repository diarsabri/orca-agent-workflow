#!/usr/bin/env python3
"""Exercise scoped workflow and review-gate mechanics in a disposable repo; zero model calls."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from orca_agent_workflow import review_gate, task_plan, task_scope  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="orca-workflow-demo-") as directory:
        project = Path(directory).resolve() / "project"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "orca_agent_workflow",
                "init",
                "--target",
                str(project),
                "--name",
                "Synthetic Demo",
                "--repository",
                "example/demo",
                "--coordinator",
                "claude",
                "--apply",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        )
        for folder in ("docs", "specs"):  # setup creates neither; an application has its own
            (project / folder).mkdir()
        (project / "docs/guide.md").write_text("original\n", encoding="utf-8", newline="\n")
        (project / "private.txt").write_text("synthetic unlisted input\n", encoding="utf-8", newline="\n")
        spec = """---
status: approved
---
# Synthetic approved fixture, not a real user task
## Sensitive files
None.
```agent-task
{"tier":"light","implementer":{"read":["docs/guide.md"],"write":["docs/guide.md"],"sensitive":[]},"review":{"read":[]}}
```
"""
        (project / "specs/demo.md").write_text(spec, encoding="utf-8", newline="\n")

        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-C", str(project), *args], text=True).strip()

        def commit(message: str) -> str:
            git("add", ".")
            git(
                "-c",
                "user.name=Synthetic Demo",
                "-c",
                "user.email=demo@example.invalid",
                "commit",
                "-qm",
                message,
            )
            return git("rev-parse", "HEAD")

        git("init", "-q")
        base = commit("synthetic fixture")

        # 1. Scoped file-broker enforcement
        block = task_plan.load_block(project / "specs/demo.md")
        out = task_plan.plan_implementer(project, "specs/demo.md", block, 1, base)
        scope = task_scope.Scope(out / "scope.json")
        assert scope.call("read_file", {"path": "docs/guide.md"})["text"] == "original\n"
        for label, tool, args in (
            ("Unlisted read (private.txt)", "read_file", {"path": "private.txt"}),
            (
                "Protected control write (.agents/workflow.json)",
                "write_file",
                {"path": ".agents/workflow.json", "content": "{}\n"},
            ),
        ):
            try:
                scope.call(tool, args)
            except (PermissionError, ValueError):
                print(f"[scope]       {label}: DENIED")
            else:
                raise AssertionError(f"{label} unexpectedly allowed")

        scope.call(
            "write_file",
            {"path": "docs/guide.md", "content": "updated by a synthetic file-tool call\n"},
        )
        head = commit("synthetic scoped edit")
        task_plan.plan_reviewer(project, "specs/demo.md", block, 1, base)
        print("[scope]       Approved edit (docs/guide.md) -> frozen review manifest: PASS")

        # 2. Base-commit policy trust anchor & revision-bound review-gate checks
        base_policy_bytes = subprocess.check_output(
            ["git", "-C", str(project), "show", f"{base}:.agents/workflow.json"]
        )
        base_policy_digest = hashlib.sha256(base_policy_bytes).hexdigest()
        base_policy = task_scope.roles_policy(task_scope.load_config(base_policy_bytes))
        planner_profile = review_gate.enabled_profiles(base_policy, "planner")[0]
        reviewer_profile = review_gate.enabled_reviewers(base_policy)[0]

        def synthetic_record(**overrides: object) -> dict[str, object]:
            record: dict[str, object] = {
                "version": 1,
                "repository": base_policy["repository"],
                "head_sha": head,
                "base_sha": base,
                "policy_sha256": base_policy_digest,
                "planner": {"agent": planner_profile["agent"], "model": planner_profile["model"]},
                "implementation_authorship": "agent",
                "implementer_session_id": "synthetic-impl-01",
                "reviewer": {
                    "agent": reviewer_profile["agent"],
                    "requested_model": reviewer_profile["model"],
                    "effective_model": reviewer_profile["model"],
                    "session_id": "synthetic-rev-02",
                    "dispatch_id": "synthetic-disp-02",
                    "fresh_session": True,
                },
                "coverage": {
                    "complete_diff": True,
                    "acceptance_criteria": True,
                    "test_evidence": True,
                },
                "verdict": "pass",
                "findings": [],
                "sensitive_files_reviewed": [],
                "launch_receipt_sha256": hashlib.sha256(b"synthetic-launch\n").hexdigest(),
                "review_report_sha256": hashlib.sha256(b"synthetic-report\n").hexdigest(),
                "summary": "Synthetic validation fixture.",
            }
            record.update(overrides)
            return record

        # Case A: Branch tampers with working-tree policy; gate still anchors to base commit
        tampered_digest = hashlib.sha256(b'{"tampered": true}\n').hexdigest()
        errs = review_gate.validate_review(
            synthetic_record(policy_sha256=tampered_digest),
            base_policy,
            head=head,
            base=base,
            policy_digest=base_policy_digest,
        )
        assert "review policy changed" in errs, errs
        print("[review-gate] Branch-tampered policy digest (vs git show <base>:): REJECTED")

        # Case B: Review recorded against a stale commit after a new commit lands
        errs = review_gate.validate_review(
            synthetic_record(head_sha=base),
            base_policy,
            head=head,
            base=base,
            policy_digest=base_policy_digest,
        )
        assert "stale or missing head_sha" in errs, errs
        print("[review-gate] Stale review after new commit: REJECTED")

        # Case C: Silent model fallback during quota/rate-limit
        fallback_reviewer = dict(synthetic_record()["reviewer"])  # type: ignore[arg-type]
        fallback_reviewer["effective_model"] = "claude-haiku-4-5"
        errs = review_gate.validate_review(
            synthetic_record(reviewer=fallback_reviewer),
            base_policy,
            head=head,
            base=base,
            policy_digest=base_policy_digest,
        )
        assert any("model fallback" in e for e in errs), errs
        print("[review-gate] Silent model fallback (requested != effective): REJECTED")

        # Case D: Implementer attempting to review its own work
        self_reviewer = dict(synthetic_record()["reviewer"])  # type: ignore[arg-type]
        self_reviewer["session_id"] = "synthetic-impl-01"
        errs = review_gate.validate_review(
            synthetic_record(reviewer=self_reviewer),
            base_policy,
            head=head,
            base=base,
            policy_digest=base_policy_digest,
        )
        assert "implementer cannot review its own work" in errs, errs
        print("[review-gate] Self-review by implementer session: REJECTED")

        # Case E: Complete, revision-bound synthetic record passes consistency checks
        errs = review_gate.validate_review(
            synthetic_record(),
            base_policy,
            head=head,
            base=base,
            policy_digest=base_policy_digest,
        )
        assert errs == [], errs
        print("[review-gate] Fresh revision-bound review record: PASS")
        print("Model calls: 0. Independent model review: not run.")


if __name__ == "__main__":
    main()
