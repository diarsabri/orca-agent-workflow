# Architecture

```mermaid
flowchart LR
    U[User] --> P[Planner / Coordinator]
    P --> S[Approved committed spec]
    S --> M[Task manifest & brief]
    M --> I[Scoped implementer]
    I --> D[Changes + report]
    D --> G[Coordinator checks in offline container]
    G --> R[Fresh independent reviewer]
    R --> E[Revision-bound evidence gate]
    E --> H[Human PR merge]
    O[Orca workspaces & tasks] --- P
    O --- I
```

## Core design principles

1. **Role separation.** Planning needs full codebase context; implementation benefits from a narrow, explicit file scope; review needs a fresh context and the complete diff. Separating those roles makes permission boundaries and handoffs explicit across providers.
2. **Spec as access contract.** An approved, committed spec under `specs/` defines both acceptance criteria and exact `read`, `write`, and `sensitive` paths. Workers cannot expand their own scope.
3. **Policy read from the reviewed base commit.** Neither a feature branch nor a worker can weaken its own rules: `scope prepare` and `review-gate` load `.agents/workflow.json` via `git show <base>:.agents/workflow.json`, never from the working tree.
4. **Thin repository footprint.** Adopting projects receive **27 files** (shared contract, `.agents/workflow.json`, thin `.agents/workflow.py` launcher, skills, and thin client adapters) and zero runtime code unless `--vendor` is requested. See [installed-files.md](installed-files.md).

---

## Runtime pinning & trust anchor

The runtime lives in the zero-dependency Python 3.11+ package `orca-agent-workflow` (`src/orca_agent_workflow/`).

- Each adopting project pins one version in `.agents/workflow.json` (`runtime.version`).
- `.agents/workflow.py` dispatches to `.agents/runtime/` when vendored, or runs `uvx orca-agent-workflow@<version>` otherwise.
- Every command except `init`, `migrate`, and `review-gate` refuses to run if its runtime version differs from the project pin.
- `review-gate` checks itself against the runtime pin at the reviewed `--base` commit, so a branch editing `.agents/workflow.json` or `.agents/workflow.py` gains no authority until reviewed and merged.

### The three Git revisions

During adoption and task execution, `adoption.py` tracks three distinct Git references:

| Revision | What it represents | Why it matters |
| --- | --- | --- |
| **Workspace `HEAD`** | Current checkout commit | What `start` branches from and what `plan` records as the task baseline. |
| **Gate base (`origin/HEAD`)** | Trusted remote default branch | Recommended ref for building the trusted Docker gate image. |
| **Worker policy base (`merge-base`)** | Common ancestor of the task branch and base | Commit from which `scope prepare` reads trusted `.agents/workflow.json` policy. |

---

## Component & module map

| Component | Module(s) | Responsibility |
| --- | --- | --- |
| **CLI, policy & providers** | `cli.py`, `__main__.py`, `executables.py`, `policy.py`, `providers.py`, `orca_client.py`, `.agents/workflow.py` | Routes the 14 subcommands, enforces version pinning, loads base-commit policy, manages the `ProviderAdapter` registry, and resolves host/Orca executables safely across POSIX and Windows. |
| **Adoption & migration** | `install.py`, `migrate.py`, `adoption.py`, `skills/setup-orca-workflow/scripts/adopt.py` | Safe non-overwriting scaffold (`init`), `.tmp/orca-agent-workflow/merge/` staging, v1 `migrate`, revision discovery, and Orca bootstrap. |
| **Task intake & contract checks** | `start.py`, `check_sync.py`, `doctor.py` | Launches fresh Orca worktrees with non-retrying launch receipts (`start`/`status`), validates skill/adapter parity (`check`), and checks local prerequisites (`doctor`). |
| **Task planning** | `task_plan.py`, `sensitive.json` | Parses an approved spec's `agent-task` JSON, validates paths and sensitive declarations, and writes manifests/briefs under `.tmp/agent-tasks/`. |
| **Scoped worker broker & supervision** | `task_scope.py`, `resume_dispatch.py` | Freezes single-file MCP broker bundles (`prepare`), runs self-probes (`probe`), supervises Claude with file-only tools (`launch`/`serve`/`revoke`), and handles macOS Claude folder-trust handoffs (`resume-dispatch`). |
| **Isolated & native checks** | `run_gates.py`, `gate*.Dockerfile`, `native.py` | Builds trusted Docker images from committed refs (or built-in `stdlib`/`python-deps`/`node` presets) and runs checks against clean Git snapshots with `--network=none` (`gate`, also standalone), plus reviewed macOS/Xcode simulator tests (`native-check`). |
| **Independent review & evidence gate** | `review.py`, `codex_review.py`, `review_gate.py` | Orchestrates standalone Orca-free fresh read-only reviews with auto-corroborated `review.json` (`review`), qualifies/runs Codex reviews (`codex-review`), and validates revision-bound review receipts, base policy hashes, coverage, and sensitive-file checks (`review-gate`). |
| **Skills & recovery** | `.agents/skills/*`, `session_context.py` | Canonical markdown procedures (5 project skills + 1 standalone setup skill) and model-free Claude/Codex JSONL transcript recovery. |

---

## Packaging & portability

- **Template storage:** Scaffold files live under `src/orca_agent_workflow/template/` without leading dots (`agents/`, `claude/`, `opencode/`, `githooks/`, `gitignore`, `gitattributes`) so wheel builds preserve every file; `install.py` restores leading dots and version-pins documentation URLs (`/blob/main/` → `/blob/v<version>/`) on install.
- **Standalone setup skill:** `skills/setup-orca-workflow/` is self-contained (its own `SKILL.md`, `scripts/adopt.py`, `references/adoption.md`, and `LICENSE`) so it installs cleanly via Skills CLI (`npx skills add ... --copy`) with no dependency on a local clone of this repository.

---

## Related docs

- [Skills guide](skills.md) — What each of the 6 skills does and when it runs.
- [Installed files & CLI reference](installed-files.md) — Exact file inventory and all 13 `workflow.py` commands.
- [Security model](security.md) — Detailed confinement mechanics and threat-model boundaries.
- [Compatibility](compatibility.md) — Supported clients, OS caveats, and qualification requirements.
