# Installed files & CLI reference

Running `uvx orca-agent-workflow@0.2.1 init --target ./my-project --apply` installs **27 files** into the target repository by default. Pass `--minimal` to install only **3 paths** (`.agents/workflow.json`, `AGENTS.md`, `.gitignore`) when using per-user plugin/skill installs (`.claude-plugin/` or `.codex-plugin/`).

No runtime Python code is copied into your repo unless you pass `--vendor`, and `init` **never** writes into `README.md`, `LICENSE`, `docs/`, `tests/`, `specs/`, or `scripts/`.

---

## Default file tree (27 files)

```text
my-project/
├── AGENTS.md
├── CLAUDE.md
├── .gitignore
├── .gitattributes
├── .agents/
│   ├── LICENSE
│   ├── README.md
│   ├── WORKFLOW.md
│   ├── workflow.json
│   ├── workflow.py
│   ├── docs/
│   │   ├── cross-provider.md
│   │   ├── task-permissions.md
│   │   └── roles/
│   │       └── implementer.md
│   └── skills/
│       ├── project-handoff/
│       │   └── SKILL.md
│       ├── review-pr/
│       │   ├── SKILL.md
│       │   └── references/
│       │       ├── record.example.json
│       │       └── reviewer.md
│       ├── session-recover/
│       │   ├── SKILL.md
│       │   ├── references/
│       │   │   └── recovery.md
│       │   └── scripts/
│       │       └── session_context.py
│       ├── spec-and-delegate/
│       │   ├── SKILL.md
│       │   └── references/
│       │       └── spec-template.md
│       └── start-task/
│           └── SKILL.md
└── .claude/
    └── skills/
        ├── project-handoff/SKILL.md
        ├── review-pr/SKILL.md
        ├── session-recover/SKILL.md
        ├── spec-and-delegate/SKILL.md
        └── start-task/SKILL.md
```

---

## What each file does

### Root contract & Git rules (4 files)

| File | Purpose |
| --- | --- |
| `AGENTS.md` | Shared, provider-agnostic agent contract. Routes substantive tasks to `.agents/skills/start-task/SKILL.md` and sets repository boundaries (branches, approved specs, isolated checks, review, credentials). |
| `CLAUDE.md` | 4-line Claude Code entry point (`@AGENTS.md`) pointing Claude to the shared contract and `.agents/skills/`. |
| `.gitignore` | Appends `.tmp/` and `.agents/runtime/**/__pycache__/` so local task manifests, review evidence, merge candidates, and bytecode stay out of Git. |
| `.gitattributes` | Forces LF line endings (`text eol=lf`) on `.agents/**`, `.claude/**`, `.opencode/**`, and `.githooks/**` across macOS, Linux, and Windows. |

### Core configuration, launcher & guides under `.agents/` (5 files)

| File | Purpose |
| --- | --- |
| `.agents/workflow.json` | Single source of truth for the project: pinned `runtime` version, `project` name/repo/stack/checks/coordinator, `max_fix_rounds`, cross-provider review preference, exact `roles` profiles (`planner`, `implementer`, `reviewer`), Docker `gates` settings, and custom `sensitive_patterns`. Never overwritten if already present. |
| `.agents/workflow.py` | Executable thin launcher (`0755`). Runs the exact version pinned in `.agents/workflow.json`—using `.agents/runtime/` when vendored, or `uvx orca-agent-workflow@<version>` otherwise. |
| `.agents/README.md` | Contributor-facing guide inside your repo explaining how to set up dependencies on a new machine, start tasks, and use the installed workflow. Doc links to this kit are version-pinned automatically at install time. |
| `.agents/WORKFLOW.md` | Concise end-to-end execution runbook (`Planner → spec → implementer → checks → reviewer → human merge`) and adoption checklist. |
| `.agents/LICENSE` | The kit's MIT license notice, kept inside `.agents/` so your application's root `LICENSE` stays untouched. |

### Operational docs under `.agents/docs/` (3 files)

| File | Purpose |
| --- | --- |
| `.agents/docs/task-permissions.md` | Coordinator command runbook for `plan`, `scope prepare/probe/launch/revoke`, `resume-dispatch`, `codex-review qualify/run`, and `gate`. |
| `.agents/docs/cross-provider.md` | Light vs. full tier rules, cross-provider reviewer selection and disclosed fallback reasons, and base-pinned `review-gate` usage. |
| `.agents/docs/roles/implementer.md` | Role instructions injected into scoped implementer workers (paged file-only reads/writes, `task.request_scope`, `task.mailbox`, `task.report`, no shell/tests). |

### Canonical workflow skills under `.agents/skills/` (10 files)

| File | Purpose |
| --- | --- |
| `.agents/skills/start-task/SKILL.md` | Default coordinator intake skill. |
| `.agents/skills/spec-and-delegate/SKILL.md` | Spec drafting, approval, and scoped delegation procedure. |
| `.agents/skills/spec-and-delegate/references/spec-template.md` | Approved spec template containing the `agent-task` JSON block. |
| `.agents/skills/review-pr/SKILL.md` | Fresh independent review and evidence-gate procedure. |
| `.agents/skills/review-pr/references/reviewer.md` | Read-only reviewer contract injected into reviewer sessions. |
| `.agents/skills/review-pr/references/record.example.json` | Example schema for normalized local `review.json` evidence. |
| `.agents/skills/project-handoff/SKILL.md` | Curated checkpoint and planned client-handoff procedure. |
| `.agents/skills/session-recover/SKILL.md` | Receiving-side recovery procedure for stalled or rate-limited sessions. |
| `.agents/skills/session-recover/references/recovery.md` | 6-step receiving-side recovery protocol. |
| `.agents/skills/session-recover/scripts/session_context.py` | Standalone, model-free Claude/Codex JSONL transcript inspector (`list` / `read`). |

See the [skills guide](skills.md) for how each skill works in detail.

### Claude discovery adapters under `.claude/skills/` (5 files)

Five 12-line wrappers (`start-task`, `spec-and-delegate`, `review-pr`, `project-handoff`, `session-recover`), each importing `@../../../.agents/skills/<name>/SKILL.md` so Claude Code auto-discovers the canonical skills without duplicating instructions.

---

## Optional install flags

| Flag | Added files | What it installs |
| --- | --- | --- |
| `--minimal` | **3 paths total** | Installs only `.agents/workflow.json` (`install_mode: "minimal"`), compact `AGENTS.md` (merge candidate if existing), and `.gitignore` `.tmp/` rule; pair with per-user plugin manifests (`.claude-plugin/`, `.codex-plugin/`). |
| `--opencode` | **+5 files** (32 total) | Thin command adapters in `.opencode/commands/{start-task,spec-and-delegate,review-pr,project-handoff,session-recover}.md` routing OpenCode to `AGENTS.md` and `.agents/skills/`. |
| `--pre-push-hook` | **+1 file** (28 total) | Executable `.githooks/pre-push` script blocking direct pushes to `main` and `master`. Not enabled automatically; activate with `git config core.hooksPath .githooks`. |
| `--vendor` | **+62 files** (89 total) | Copies the entire `orca_agent_workflow` package into `.agents/runtime/orca_agent_workflow/` (25 Python modules, 3 gate Dockerfiles, `sensitive.json`, and 33 packaged template files) so `.agents/workflow.py` runs completely offline without `uvx` or PyPI. |

### Vendored runtime modules (`--vendor`)

When `--vendor` is used, `.agents/runtime/orca_agent_workflow/` contains:

| Module / Asset | Role |
| --- | --- |
| `cli.py`, `__init__.py`, `__main__.py`, `executables.py`, `policy.py`, `providers.py`, `orca_client.py` | Command router, version pin enforcement, safe executable resolution, base-commit policy loading, extensible `ProviderAdapter` registry, and Orca CLI RPC client. |
| `install.py`, `migrate.py`, `adoption.py` | `init` scaffolder (full & `--minimal`), `migrate` helper (v1 & `--minimal`), and 3-revision (`workspace`/`gate`/`worker`) discovery. |
| `start.py`, `check_sync.py`, `doctor.py` | Orca workspace launcher (`start`/`status`), contract validator (`check`, full & minimal modes), and prerequisite probe (`doctor`). |
| `task_plan.py`, `sandbox_worker.py`, `task_scope.py`, `resume_dispatch.py` | Intent & file-scope planner (`plan`), credential-scrubbed sandboxed worker runner (`sandbox-worker`), opt-in file-only MCP broker (`scope`), and macOS Claude folder-trust waiter (`resume-dispatch`). |
| `run_gates.py`, `gate*.Dockerfile`, `native.py` | Offline Docker check runner (`gate`, including standalone zero-config `--base`/`--cmd`/`--preset`), starter images (`stdlib`, `python-deps`, `node`), and macOS/Xcode host test runner (`native-check`). |
| `review.py`, `review_gate.py`, `codex_review.py`, `gemini_review.py`, `eval_review.py`, `decision_brief.py`, `sensitive.json` | Unified standalone read-only review runner (`review`), revision-bound validator (`review-gate`), Codex & Gemini CLI adapters (`codex-review`, `gemini-review`), labeled-diff reviewer eval harness (`eval-review`), fail-closed advisory router (`decision-brief`), and built-in sensitive path rules. |
| `template/` | Packaged scaffold assets (kept so a vendored copy remains self-contained). |

---

## Safe installation & merge behavior

`init` is designed for existing repositories with custom rules:

1. **Preview by default:** Running `init` without `--apply` prints a JSON plan showing the action for every path (`create`, `unchanged`, `keep`, `append-rules`, or `merge`) without modifying disk.
2. **Never overwrites existing files:**
   - Missing files are created exclusively (`O_CREAT | O_EXCL`, refusing symlinks).
   - Existing `.gitignore` and `.gitattributes` only receive missing workflow rule lines appended under `# Orca agent workflow`.
   - Existing `.agents/workflow.json` is kept untouched.
   - Any other differing file (such as your existing `AGENTS.md` or `CLAUDE.md`) is left untouched; the kit's proposed version is written to `.tmp/orca-agent-workflow/merge/<path>` and listed in `requires_merge`.
3. **Executable bits on Windows:** Because Windows file modes do not track POSIX executable bits, `init --apply` prints the exact `git add --chmod=+x` command for `.agents/workflow.py` (and `.githooks/pre-push` when enabled).

---

## CLI reference (`.agents/workflow.py`)

Every workflow operation runs through the pinned launcher `python3 .agents/workflow.py <command>` (or `python` / `py -3` on Windows):

| Command | Purpose |
| --- | --- |
| `status` | Show repository contract state, pinned runtime, configured checks, and suggested next step (read-only). |
| `doctor` | Inspect local prerequisites (`python3`, `git`, `orca`, `claude`, `codex`, `docker`) and contract health (read-only JSON). |
| `check` | Verify `.agents/workflow.json`, exact model IDs, role rules, and thin skill/adapter parity. |
| `start [TASK]` | Open a fresh Orca worktree from the current committed checkout and hand off a new coordinator (`--dry-run`, `--wait-for-task`). |
| `plan` | Build an exact-path task manifest and brief from an approved spec (`--role implementer` or `--role reviewer --base <sha>`). |
| `scope` | Manage opt-in file-only scoped Claude bundles (`prepare`, `probe`, `launch`, `serve`, `revoke`). |
| `sandbox-worker` | Run a native Claude or Codex worker in a credential-scrubbed worktree or Docker sandbox with full local test iteration and structured `worker-receipt.json`. |
| `resume-dispatch` | Wait for local macOS Claude folder-trust acceptance in an Orca terminal and dispatch the prepared brief once. |
| `gate` | Build a trusted Docker image from a reviewed ref (or `--preset stdlib\|python-deps\|node`) and run checks (`--cmd` or configured checks) in an offline container snapshot; works standalone without `.agents/`. |
| `native-check` | Run reviewed Apple/Xcode simulator tests (`xcodebuild test`) on a macOS coordinator host and emit structured evidence JSON. |
| `review` | Run a fresh standalone read-only diff review (Claude, Codex, or Gemini CLI; no Orca or `.agents/` required), auto-assemble corroborated `review.json`, and validate via `review-gate`. |
| `codex-review` | Qualify a local Codex binary/profile (`qualify`) and run a frozen-input read-only Codex review (`run`). |
| `gemini-review` | Qualify a local Gemini CLI binary (`qualify`, macOS/Linux/Windows) and run a frozen-input read-only Gemini review (`run`). |
| `review-gate` | Validate revision-bound review evidence (`report.md`, `launch.json`, `review.json`, `sensitive-paths.txt`, and base policy) at the base commit's pinned version. |
| `eval-review` | Score any read-only reviewer against the built-in 6-case synthetic defect/clean corpus or local `--cases` with strict label isolation (`--dry-run` verifies isolation with 0 model calls). |
| `decision-brief` | Deterministically route `gate` + `review` + worker evidence into `revise`, `escalate`, or `ready_for_human_merge` (fail-closed) and emit PR-ready Markdown/JSON briefs plus local advisory history metrics. |
| `init` | Preview or apply workflow adoption into a target repository (`--target`, `--apply`, `--minimal`, `--vendor`, `--opencode`, `--pre-push-hook`). |
| `migrate` | Preview or apply migration from legacy v1 layouts or shrink a full v0.2 checkout to minimal mode (`--minimal`) without deleting files. |

---

## Related docs

- [Skills guide](skills.md) — Detailed reference for all 6 skills.
- [Getting started](getting-started.md) — End-to-end adoption and first-task walkthrough.
- [Architecture](architecture.md) — How the launcher, policy trust anchor, broker, and gates interact.
- [Security model](security.md) — Confinement boundaries and threat-model limits.
