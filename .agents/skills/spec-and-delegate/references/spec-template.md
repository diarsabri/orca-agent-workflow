---
title: Describe the intended change
status: draft
---

# Task spec

## Goal

Describe the user-facing intent, observable behavior, and exact inputs/outputs.

## Invariants

- Record non-negotiable properties the implementation must preserve (compatibility,
  security boundaries, data integrity, or architectural rules).

## Acceptance criteria

- List concrete, verifiable outcomes and how success will be checked.

## Out of scope

- Record explicit task boundaries and decisions the worker must not expand.

## Routing

Record the planner and the exact enabled implementer and independent reviewer profiles
selected from `.agents/workflow.json`, plus the coordinator/project worktree.

## Sensitive files

None. If the task must modify gate, build, or deploy inputs, list each file in backticks
with its reason (required for full-tier file-broker tasks and audited in sandbox receipts).

## Verification and operational permissions

List actual coordinator gate commands, trusted dependencies, and expected outputs.
Infrastructure/network/credentials/service operations: none unless separately approved
with an exact target, action, purpose, and expiry. Workers get none.

## Optional: file-broker scope (only required for `--confinement file-broker`)

Omit this block for lightweight Intent & Invariant specs executed with sandboxed native
workers (`--confinement sandbox` / `sandbox-worker`). Include an exact `agent-task`
file-list block only when opting into the file-only MCP broker (`--confinement file-broker`):

```agent-task
{
  "tier": "light",
  "implementer": {"read": [], "write": [], "sensitive": []},
  "review": {"read": []}
}
```
