# Using this project's Orca workflow

This repository uses [Orca Agent Workflow](https://github.com/diarsabri/orca-agent-workflow) to coordinate planning, sandboxed or file-scoped implementation, isolated checks, and independent review across Claude Code, Codex, Gemini CLI, and opt-in Antigravity (using [Orca](https://github.com/stablyai/orca) for multi-worktree sessions, or standalone `gate`/`review`/`eval-review`/`decision-brief` commands).

## Setting up a new machine

Ask your coding agent to check this project's workflow configuration and install missing prerequisites (including Orca). The [agent installation procedure](https://github.com/diarsabri/orca-agent-workflow/blob/main/INSTALL.md) guides that setup while preserving this repository's configuration.

- **Orca** manages coding-agent worktrees and sessions and is required for coordinated execution (`orca status --json` checks its runtime). See Orca's [install guide](https://www.onorca.dev/docs/install) and [CLI guide](https://www.onorca.dev/docs/cli/overview) for non-Homebrew platforms or PATH registration.
- OS permission dialogs, first-launch choices, and coding-agent sign-in still require you.

## Starting a task

### Natural entry (default)

Open a fresh Claude Code or Codex session in this repository (or ask an existing session to read `AGENTS.md` and `.agents/skills/start-task/SKILL.md` once) and describe your task normally. `AGENTS.md` routes substantive implementation to `start-task`; questions, read-only exploration, and small edits stay lightweight, assigned workers/reviewers keep their roles, and follow-ups continue the current task.

*(Routing is instruction-based, not a mandatory execution hook; enforcement happens in the scoped tools and review gates.)*

### Explicit new Orca worktree

From a clean, committed checkout:

```sh
python3 .agents/workflow.py start "Describe what you want to build or change"
```

Orca opens a fresh worktree with your configured coordinator and planning instructions. Discuss the goal, approve the spec, and let the coordinator handle scoped implementation, checks, and fresh review. You review and merge the PR.

Useful read-only checks:

```sh
python3 .agents/workflow.py status
python3 .agents/workflow.py doctor
python3 .agents/workflow.py start "Your task" --dry-run
```

*(To continue an existing task in another client, use `project-handoff` or `session-recover` instead of `start`, which opens a new worktree.)*

## Configuration & runtime

- **`.agents/workflow.json`** stores project metadata, check commands, coordinator choice, exact role models, enabled profiles, Docker `gates` config, custom `sensitive_patterns`, and the pinned runtime version.
- **`.agents/workflow.py`** runs that exact pinned version via [uv](https://docs.astral.sh/uv/)'s `uvx`, or from `.agents/runtime/` when vendored. Commands refuse to run when their runtime version differs from the pin.
- Confirm real checks, gate dependencies, and scoped model/adapter readiness before launching workers—file installation alone does not qualify them.

## Reference docs

- [WORKFLOW.md](WORKFLOW.md) — End-to-end execution runbook in this repo.
- [Skills guide](https://github.com/diarsabri/orca-agent-workflow/blob/main/docs/skills.md) — What each installed skill does and when it runs.
- [Installed files & CLI reference](https://github.com/diarsabri/orca-agent-workflow/blob/main/docs/installed-files.md) — File-by-file layout (full & `--minimal`) and all 18 `workflow.py` commands.
- [Architecture](https://github.com/diarsabri/orca-agent-workflow/blob/main/docs/architecture.md), [compatibility](https://github.com/diarsabri/orca-agent-workflow/blob/main/docs/compatibility.md), and [security model](https://github.com/diarsabri/orca-agent-workflow/blob/main/docs/security.md) for the pinned runtime version.

## Upgrading from an earlier layout (v1)

Projects on the legacy v1 layout (four config files + copied `scripts/agents/`) can preview and apply migration to `.agents/workflow.json` with:

```sh
uvx orca-agent-workflow@VERSION migrate
uvx orca-agent-workflow@VERSION migrate --apply
```

`migrate` never deletes old files and stages any differing files under `.tmp/orca-agent-workflow/merge/` for review.
