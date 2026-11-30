# Orca Agent Workflow

> [!IMPORTANT]
> **This project has moved to [diarsabri/trustship](https://github.com/diarsabri/trustship)** (PyPI package: [`trustship`](https://pypi.org/project/trustship/)).
>
> All future development, releases, and standalone `uvx` CLI commands (`uvx trustship gate`, `uvx trustship review`, `uvx trustship init`) live there. This repository is archived for reference only.

**A structured, guardrailed workflow for building software with Claude Code, Codex, Gemini CLI, and Antigravity—works standalone via `uvx` on any Git repo, or with [Orca](https://github.com/stablyai/orca) for multi-worktree orchestration.**

```mermaid
flowchart LR
    P[Planner / Coordinator] --> S[Approved committed spec]
    S --> I[Scoped implementer]
    I --> G[Isolated Docker checks]
    G --> R[Fresh cross-provider review]
    R --> H[Human merge]
```

You describe a task, approve a concrete plan, and review the resulting PR. Orca manages isolated Git worktrees and agent sessions; this kit adds shared instructions, **6 skills**, and a zero-dependency Python runtime (`orca-agent-workflow`) for file-scoped delegation, offline container checks, revision-bound review verification, and session recovery.

---

## How a task works

Suppose you ask, **“Show a weekly total in my habit tracker.”**

1. **Agree on what done looks like.** Your coordinator clarifies edge cases (e.g., Monday start, zero for an empty week), writes down an Intent & Invariant spec (objective, acceptance criteria, invariants, and verification commands), and gets your approval.
2. **Build inside an explicit sandbox.** Orca gives the task its own worktree. A credential-scrubbed `sandbox-worker` (Claude or Codex) implements and iterates against local tests, or an opt-in Claude file-only broker restricts edits to exact approved paths.
3. **Verify in isolation and get a fresh reading.** Checks run in a clean, offline Docker container (`--network=none`, no host env) using built-in `stdlib`, `python-deps`, or `node` presets (or your own Dockerfile). A fresh reviewer from a different provider (Claude, Codex, or Gemini CLI) checks the complete diff against the spec and test evidence.
4. **Decide whether to merge.** You get the PR, exact checks run, reviewer findings, and an optional `decision-brief` summarizing open risks—and you make the merge decision.

### Five failure modes it prevents

- **Branches weakening their own rules** — Policy and gate Dockerfiles are read from the reviewed base commit (`git show <base>:.agents/workflow.json`), never the working tree.
- **Implementers leaking secrets or wandering out of scope** — `sandbox-worker` strips host credentials before running local test loops, and the opt-in Claude file broker serves approved file tools only (no shell, network, or commits).
- **Host-only test passes** — `gate` streams a clean Git snapshot into a disposable offline Docker container.
- **Stale or incomplete AI reviews** — `review-gate` rejects stale commit SHAs, silent model fallbacks, self-review, or unreviewed sensitive files.
- **Duplicate writers on retry or handoff** — Non-retrying launch receipts and model-free transcript inspection (`session-recover`) prevent overlapping writers.

---

## The 6 skills at a glance

One standalone skill handles adoption; **5 workflow skills** live inside your repository under `.agents/skills/` with thin discovery wrappers for Claude Code (`.claude/skills/`) and optionally OpenCode (`.opencode/commands/`).

| Skill | Where it lives | What it does |
| --- | --- | --- |
| **`setup-orca-workflow`** | Kit repo / Skills CLI (not copied by `init`) | Bootstraps Orca, previews/applies `init`, merges existing instructions, configures checks, and verifies adoption. |
| **`start-task`** | `.agents/skills/start-task/` | Default coordinator intake. Routes substantive work from discovery through review while keeping questions and tiny edits lightweight. |
| **`spec-and-delegate`** | `.agents/skills/spec-and-delegate/` | Turns a settled design into a user-approved, committed spec under `specs/` and delegates bounded file-only edits. |
| **`review-pr`** | `.agents/skills/review-pr/` | Arranges a fresh, read-only review of the complete `base..head` diff and validates evidence via `review-gate`. |
| **`project-handoff`** | `.agents/skills/project-handoff/` | Saves a curated checkpoint under `docs/handovers/` and transfers an active task cleanly between clients. |
| **`session-recover`** | `.agents/skills/session-recover/` | Reads local Claude/Codex JSONL transcripts without model calls and verifies writer exit before taking over a stalled session. |

Read the [complete skills guide](docs/skills.md) for triggers, inputs/outputs, bundled scripts, and lifecycle flow.

---

## What gets added to your repository

Running `init --apply` installs **27 files** by default—zero runtime code, and nothing under `README.md`, `LICENSE`, `docs/`, `tests/`, or `specs/`. Existing files are never overwritten; conflicts are staged under `.tmp/orca-agent-workflow/merge/`.

```text
your-repo/
├── AGENTS.md                        # Shared contract + default routing to start-task
├── CLAUDE.md                        # Thin Claude entry point (@AGENTS.md)
├── .gitignore                       # Appends .tmp/ and runtime __pycache__/ rules
├── .gitattributes                   # Enforces LF line endings on workflow files
├── .agents/
│   ├── workflow.json                # Single config: checks, roles/models, gates, runtime pin
│   ├── workflow.py                  # Pinned launcher (runs via uvx or vendored runtime)
│   ├── README.md                    # Day-to-day workflow guide for your contributors
│   ├── WORKFLOW.md                  # End-to-end execution runbook
│   ├── LICENSE                      # Kit MIT notice (keeps your repo LICENSE untouched)
│   ├── docs/                        # Permission runbook, cross-provider rules, implementer prompt
│   └── skills/                      # 5 canonical workflow skills + templates + recovery script
└── .claude/
    └── skills/                      # 5 thin Claude discovery wrappers pointing to .agents/skills/
```

**Optional flags:** `--minimal` installs only **3 paths** (`.agents/workflow.json`, `AGENTS.md`, `.gitignore`) for per-user plugin/skill installs (`.claude-plugin/` and `.codex-plugin/`), `--opencode` adds 5 OpenCode command adapters (`.opencode/commands/`), `--pre-push-hook` adds `.githooks/pre-push` (opt-in protected-branch guard), and `--vendor` copies the Python runtime into `.agents/runtime/` (+62 files) so you don't need `uvx` or PyPI at run time.

See [installed files & CLI reference](docs/installed-files.md) for a file-by-file breakdown and all 18 `.agents/workflow.py` commands.

---

## Quick start

### Option 1: Try standalone checks & review with zero committed files (no Orca required)

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). Run base-trusted offline Docker checks or a fresh read-only review on **any plain Git repository** without committing any workflow files:

```sh
# Offline Docker checks using committed dependency manifests from main
uvx orca-agent-workflow@0.2.1 gate --base main --preset python-deps --cmd "pytest"

# Fresh read-only diff review + automatic review-gate validation (--dry-run previews with 0 model calls)
uvx orca-agent-workflow@0.2.1 review --base main --reviewer claude:claude-opus-5-5 --dry-run

# Benchmark a reviewer against labeled synthetic diffs, or generate an advisory decision brief
uvx orca-agent-workflow@0.2.1 eval-review --dry-run
uvx orca-agent-workflow@0.2.1 decision-brief --base main
```

### Option 2: Adopt the full workflow in a repository (CLI preview/apply)

`init` previews by default and only writes with `--apply`:

```sh
uvx orca-agent-workflow@0.2.1 init --target ./my-project
uvx orca-agent-workflow@0.2.1 init --target ./my-project --apply
```

### Option 3: Let your coding agent set it up

Open your project in **Claude Code, Codex, or OpenCode** and paste:

```text
Set up https://github.com/diarsabri/orca-agent-workflow in this project.
Follow INSTALL.md, install Orca if needed, preserve my existing work,
and show me what you verified.
```

Prefer installing the setup skill explicitly? Run `npx skills add diarsabri/orca-agent-workflow --skill setup-orca-workflow --copy`.

### Option 4: Try the mechanics offline (no model account or Orca needed)

```sh
git clone https://github.com/diarsabri/orca-agent-workflow
cd orca-agent-workflow
python3 examples/offline_demo.py
python3 -m unittest discover -s tests -q
```

The offline demo creates a disposable repo, enforces allowed vs. denied file reads/writes, and exercises `review-gate` against policy tampering, stale commits, silent model fallback, and self-review — with zero model calls:

```text
[scope]       Unlisted read (private.txt): DENIED
[scope]       Protected control write (.agents/workflow.json): DENIED
[scope]       Approved edit (docs/guide.md) -> frozen review manifest: PASS
[review-gate] Branch-tampered policy digest (vs git show <base>:): REJECTED
[review-gate] Stale review after new commit: REJECTED
[review-gate] Silent model fallback (requested != effective): REJECTED
[review-gate] Self-review by implementer session: REJECTED
[review-gate] Fresh revision-bound review record: PASS
Model calls: 0. Independent model review: not run.
```

---

## Provider & platform support

| Surface | Status | Notes |
| --- | --- | --- |
| **Planner / Coordinator** | Claude Code or Codex | Configured in `.agents/workflow.json` with exact model IDs. Opt-in experimental Gemini 4 Neon planner via Antigravity (`agy`). |
| **Implementer** | Sandboxed native worker (`sandbox-worker`) or Claude file-only broker | Lightweight Intent & Invariant specs run via `sandbox-worker` (scrubbed env, full test loop); opt-in `--confinement file-broker` uses the Claude MCP broker. |
| **Independent Reviewer** | Claude Code, Codex (opt-in), or Gemini CLI (opt-in) | Codex (`codex-review qualify`, macOS/Linux) and Gemini CLI (`gemini-review qualify`, macOS/Linux/Windows) unlock cross-family review. |
| **OpenCode** | Setup & shared instructions | Confined worker dispatch is not qualified. |
| **Checks & OS** | macOS, Linux, Windows (native) | Docker runs offline gates with built-in `stdlib`, `python-deps`, and `node` presets (or custom Dockerfiles); `native-check` supports Apple/Xcode host tests on macOS. |

---

## Documentation

Browse the [documentation index](docs/README.md) or jump directly to:

| Document | What it covers |
| --- | --- |
| [docs/getting-started.md](docs/getting-started.md) | Walk through your first task from setup to human merge. |
| [docs/setup-reference.md](docs/setup-reference.md) | Detailed setup, Orca bootstrap, manual CLI flags, Antigravity planner handoff, `native-check`, and `migrate`. |
| [docs/skills.md](docs/skills.md) | Detailed breakdown of all 6 skills: triggers, inputs, outputs, references, and bundled scripts. |
| [docs/installed-files.md](docs/installed-files.md) | Exact 27-file layout (and 3-path `--minimal` mode), optional flags (`--minimal`, `--opencode`, `--pre-push-hook`, `--vendor`), merge rules, and all 18 CLI commands. |
| [docs/architecture.md](docs/architecture.md) | System design, base-commit policy trust anchor, 3-revision model, runtime pinning, and package module map. |
| [docs/security.md](docs/security.md) | Confinement boundaries, POSIX/Windows broker mechanics, Docker gate isolation, and explicit threat-model non-goals. |
| [docs/compatibility.md](docs/compatibility.md) | Supported clients, Antigravity planner limits, OS/Windows caveats, and qualification requirements. |
| [docs/validation.md](docs/validation.md) | Automated checks, Docker self-tests, CI matrix, and historical validation log. |
| [INSTALL.md](INSTALL.md) | Machine-readable entry point followed by coding agents during automated setup. |

---

See [CONTRIBUTING.md](CONTRIBUTING.md). [MIT licensed](LICENSE). Independent project by Diar Sabri, built for use with separately installed [Orca](https://github.com/stablyai/orca) and coding-agent CLIs. No affiliation or endorsement is implied.
