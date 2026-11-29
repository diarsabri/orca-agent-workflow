---
title: Add opt-in Gemini 4 Neon planning through Antigravity
status: approved
---

# Task brief

## Routing

Codex `gpt-6.2-sol` coordinates on `feat/antigravity-planner`. The
scoped implementer is Claude Code `claude-sonnet-5-5`. A fresh, read-only
Claude Code `claude-opus-5-5` session reviews the complete final diff against
the trusted public base. Both Claude profiles come from the base policy.

```agent-task
{
  "tier": "full",
  "implementer": {
    "read": [
      "docs/research/2026-11-antigravity-planner.md",
      "docs/compatibility.md",
      "docs/setup-reference.md",
      "src/orca_agent_workflow/check_sync.py",
      "src/orca_agent_workflow/install.py",
      "src/orca_agent_workflow/review_gate.py",
      "src/orca_agent_workflow/start.py",
      "src/orca_agent_workflow/template/agents/workflow.json",
      "tests/kit/test_init.py",
      "tests/kit/test_workflow.py"
    ],
    "write": [
      "docs/compatibility.md",
      "docs/setup-reference.md",
      "tests/kit/test_init.py",
      "tests/kit/test_workflow.py"
    ],
    "sensitive": []
  },
  "review": {
    "read": [
      "docs/research/2026-11-antigravity-planner.md",
      "src/orca_agent_workflow/task_scope.py",
      "src/orca_agent_workflow/template/agents/workflow.json"
    ]
  }
}
```

## Goal and acceptance

1. Let a project explicitly choose Gemini 4 Neon as its planner through Google's
   Antigravity CLI. A user starts a standalone Neon session in plan mode in the
   task's Orca workspace. The session reads the shared project instructions and
   returns a draft with proposed file scope, checks and unresolved decisions.
   The existing Claude or Codex coordinator carries the draft through user
   approval, commit, scoped Claude implementation, checks and independent review.
2. Add `init --antigravity-planner MODEL`. With the flag, the generated
   `.agents/workflow.json` includes an enabled planner profile with agent
   `antigravity` and the exact model supplied. Accept only the explicit Gemini 4
   Neon effort IDs `gemini-4-neon-low`, `gemini-4-neon-medium`,
   `gemini-4-neon-high` and `gemini-4-neon-xhigh` in the planner role. The
   pilot must use an ID actually listed by the signed-in CLI. The installer
   rejects aliases and unrelated model IDs before writing any files. Existing
   projects can add the same profile through a reviewed config change.
3. Default adoption and existing Claude/Codex task starts preserve their current
   behavior. An explicit Antigravity coordinator selection is rejected with a
   useful message. If a project omits its coordinator selection, choose the first
   eligible Claude/Codex coordinator even when Neon appears first in the list.
   A project with only a Neon planner reports how to add an eligible coordinator.
4. Contract checking and revision-bound review recognize Neon only in the planner
   role. Review can credit the actual Antigravity planner only when the exact
   profile is enabled in the trusted base policy. A proposed or disabled profile
   cannot serve as its own authority. Antigravity receives no scoped implementer
   or reviewer eligibility.
5. Document the official Antigravity CLI, explicit model ID discovery, manual
   plan-mode handoff, opt-in configuration, and the point at which the existing
   coordinator becomes responsible for execution. Mark support experimental until
   a live pilot passes. Distinguish client-reported model evidence from provider
   attestation.

## Changes and scope

The file-scoped worker adds onboarding and compatibility documentation plus
installer and launcher regression coverage in the four writable files. The
coordinator owns `src/orca_agent_workflow/check_sync.py`,
`src/orca_agent_workflow/install.py`, `src/orca_agent_workflow/review_gate.py`,
`src/orca_agent_workflow/start.py` and `tests/agents/test_review_gate.py`. The
folder broker classifies those files as workflow controls and bars worker writes.
The coordinator may reconcile the worker's four files and update this spec.

## Sensitive files

No delegated writes match the approved base's sensitive-file patterns. The
coordinator's runtime and review-policy edits require full-diff independent review.

## Verification and operational permissions

Run the following using the trusted base's existing isolated gate image and
reviewed dependencies. Run executable launcher tests on the host as well if the
gate's temporary mount prevents the fake CLI fixtures from running.

- `python3 -m unittest discover -s tests -q`
- `python3 scripts/check_docs.py`
- `python3 scripts/scan_public.py`
- `python3 .agents/workflow.py check`

After local checks, qualify one live Neon plan in an isolated, synthetic Git
project inside Orca. Use the paid personal Google AI subscription via the
official Antigravity CLI and confirm the selected account, its exposed model ID
and the launch's effective model and plan mode. Use baseline quota only. The
coordinator verifies the untouched checkout after planning, seeks real approval
for the pilot's small change, and then runs the existing scoped Claude worker,
trusted checks and fresh reviewer. Record completion and gaps separately. If the
required signed-in client is unavailable or asks for folder trust, show the exact
step to the maintainer and resume the same session when possible. Do not attach
private app repositories, credentials, or raw session logs to the pilot.

The requested implementation and independent review send only the approved
brief, allowed files from the public kit, and the relevant test evidence through
the scoped Claude adapters. Worker file tools grant no shell, network, Git,
infrastructure or nested dispatch.

## Out of scope

Autonomous Google Orchestrator execution, Antigravity as a task coordinator,
Gemini implementation or review, automatic Google model selection, API billing,
or modifying existing adopter repositories. This spec authorizes local
qualification and implementation. Publication and version tagging are tracked
separately after the pilot and review.
