---
name: spec-and-delegate
description: Turn a settled change into an approved committed spec and delegate bounded implementation through the project's scoped Orca workflow.
---

# Specify and delegate

Read `AGENTS.md`, `.agents/workflow.json` and
[the workflow](../../WORKFLOW.md). Use this for a concrete planned change;
finish discovery with the coordinator before treating it as bounded implementation.

1. Draft `specs/<task>.md` from [the spec template](references/spec-template.md) with
   **Goal**, **Invariants**, **Acceptance criteria**, **Out of scope**, any
   sensitive-file reasons, and actual coordinator checks. Record the planner and select
   enabled exact implementer/reviewer profiles before approval, preferring a reviewer
   from a provider other than the planner's; never silently substitute a disabled profile.
   An exact `agent-task` file-list block is optional and only required when opting into
   `--confinement file-broker`.
2. Ask the user to approve the draft. Existing authorization governs routine work
   inside scope; a cold implementation dispatch still requires the spec itself to
   be explicitly approved. Mark `status: approved` and commit only the spec before launch.
3. Generate the task manifest and brief with `python3 .agents/workflow.py plan`
   (defaults to `sandbox` for Intent & Invariant specs, or `file-broker` when the spec
   declares an `agent-task` file list; override with `--confinement sandbox|file-broker`).
4. Execute the worker:
   - **Sandboxed native worker (default for Intent & Invariant specs):** run the native
     coding agent inside an isolated worktree checkout with a scrubbed environment so
     frontier models can iterate directly with local tests and linters while ambient
     cloud/DB/CI/API credentials stay stripped and workflow controls stay protected.
   - **File-only MCP broker (opt-in `--confinement file-broker`):** prepare, probe and
     launch the scoped client using [task permissions](../../docs/task-permissions.md),
     attach the exact Orca terminal, and end your turn after independent Orca dispatch.
5. Inspect the complete diff (and `worker-receipt.json` for sandboxed runs), run the
   base-trusted `gate` runner with approved project checks, reconcile docs and commit
   scoped work. Never execute worker-written code with inherited credentials or an
   unreviewed build/gate definition.
6. Use `review-pr` for a fresh cross-provider review of final base/head against the
   spec's invariants and acceptance criteria. Fix blockers within the configured
   automatic-round limit; new commits require fresh evidence. Report remaining blockers
   to the user when that limit is exhausted.
7. Open a PR only within authorization. CI and current review remain required;
   a human merges. Record actual outcomes and verification limits.

Direct coordinator changes remain subject to project scope and review policy and
do not require an artificial implementation worker when it would add no value.
