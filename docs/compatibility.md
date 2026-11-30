# Compatibility and limits

The original workflow was exercised in an internal macOS pilot. This public kit has its own fixture, scaffold, and container checks. A new machine or repository must run its own local qualification rather than inheriting prior receipts.

## Support matrix

| Surface | Current support | Required before real work |
| --- | --- | --- |
| **Planner / Coordinator** | Claude Code or Codex using shared files and Orca CLI | Configure an available exact model ID in `.agents/workflow.json`; preserve project authorization. |
| **Antigravity planner (Gemini 4 Neon)** | Experimental, opt-in, planner role only; manual plan-mode handoff | Sign in to the official `agy` CLI, pick an ID listed by `agy models`, enable the profile by reviewed config change, pass a live pilot. |
| **Claude implementer / reviewer** | Experimental file-only MCP broker | Verify CLI flags, `prepare` and `probe` the exact bundle, and retain lifecycle receipts. |
| **Codex reviewer** | Opt-in, disabled by default | Run `codex-review qualify`, inspect all probe results and absent targets, then deliberately enable the profile. (macOS/Linux only.) |
| **Gemini CLI reviewer** | Opt-in, cross-platform (`gemini-review`) | Run `gemini-review qualify` on macOS, Linux, or Windows; uses isolated read-only tool settings (`tools.core: []`) and `gemini-session-metadata` evidence. |
| **Sandboxed native worker** | Supported (`sandbox-worker`) | Runs Claude or Codex in a credential-scrubbed worktree or Docker sandbox with local test/lint feedback, followed by base-trusted `gate` + fresh review. |
| **Codex implementer** | Disabled | Requires separately verified native capability confinement; do not enable by flipping a flag. |
| **OpenCode** | Setup, shared instructions, and optional `--opencode` command adapters | Confined worker dispatch is not qualified. |
| **Docker gate runner** | Local Docker with pinned Linux presets (`stdlib`, `python-deps`, `node`) | Use a built-in preset or add and review a project-specific Dockerfile and `gates.inputs` for custom runtimes (e.g., Lua, Rust, system libs). |
| **Apple / Xcode host checks** | Supported on macOS (`native-check`) | Clean committed checkout, reviewed build phases, explicit simulator ID, and any `--requires` local artifacts. |
| **Windows native host** | Supported: broker, gates, adoption, and launcher (tested in CI) | Docker Desktop for gates and native `orca.exe` on PATH. Codex review qualification is macOS/Linux-only. |
| **Runtime** | `orca-agent-workflow` (Python 3.11+, stdlib only) | [uv](https://docs.astral.sh/uv/) for `uvx`, or `init --vendor` to commit a copy in `.agents/runtime/`. |

---

## Client & platform notes

### CLI version observations
The originating CLI interfaces were inspected against **`codex-cli 0.166.0`** and **Claude Code `2.1.309`**. These are compatibility observations, not pinned installer guarantees—recheck CLI flags when upgrading coding clients. Example model IDs in `.agents/workflow.json` are editable placeholders and may need adjustment for your account.

### Windows caveats
- **Prefer native `claude.exe`:** `scope prepare` pins and hashes the resolved `claude` executable and rejects `.cmd`/`.bat` shims because `cmd.exe` re-parses arguments.
- **No batch Orca launchers:** `workflow.py` and the broker refuse `.cmd`/`.bat` Orca launchers because `cmd.exe` re-parses arguments containing worker-written text.
- **Executable bits:** Windows file modes do not store POSIX `+x` bits. `init --apply` prints the exact `git add --chmod=+x` command for `.agents/workflow.py` (and `.githooks/pre-push` if enabled).
- **Python command:** Use `python` or `py -3` instead of `python3` (which often resolves to the Microsoft Store placeholder on Windows).

### Codex review qualification
- Supports versioned install folders, npm packages, Linux package layouts, and standalone `bin` binaries (granting read only to the binary file itself for shared `bin` prefixes).
- Qualification probes `codex sandbox` rather than every capability of a live `exec` session; missing probe targets are reported for operator review. No saved qualification receipt ships with this repo.
- Codex model evidence comes from client-recorded session turn context rather than a server echo. Accept and document that evidence level before enabling Codex review.

### Antigravity planner (experimental)
Gemini 4 Neon can be an opt-in planner through Google's official Antigravity CLI (`agy`). Support is **experimental until a live pilot passes** on a disposable project with the intended account. Nothing here claims the pilot has passed.

- **Role:** Planner only. Antigravity gets no scoped implementer or reviewer eligibility, and it is not a task coordinator: `start` rejects an explicit Antigravity coordinator selection. A project that omits its coordinator selection uses the first eligible Claude or Codex coordinator, even when Neon is listed first.
- **Model IDs:** Only the explicit effort IDs `gemini-4-neon-low`, `gemini-4-neon-medium`, `gemini-4-neon-high`, and `gemini-4-neon-xhigh` are accepted, and only in the planner role. The ID must also be one the signed-in CLI actually lists (`agy models`).
- **Review authority & evidence:** Revision-bound review can credit the actual Antigravity planner only when that exact profile is enabled in the trusted base policy. The reported model is client-reported evidence, not a provider attestation; recheck the effective model and plan mode after launch.
- **Permissions & quota:** Inspect effective launch arguments and permissions before trusting a pilot (a plan prompt alone does not restrict file access). Use baseline quota only and check AI Credit Overages before relying on the subscription.

Setup and the manual handoff are in the [setup reference](setup-reference.md).

### Setup skill & Orca bootstrap
- `setup-orca-workflow` is distributed as a standalone skill via Skills CLI (`npx skills add ... --copy`) or read from a temporary checkout without Node/npm. The other **five** skills (`start-task`, `spec-and-delegate`, `review-pr`, `project-handoff`, `session-recover`) live inside each adopted repository.
- Use `--copy` with the Skills CLI because Docker gate snapshots reject escaping symlinks.
- `adopt.py bootstrap --apply` automates missing Orca installation on macOS with Homebrew and starts a stopped runtime via `orca open --json`. Other platforms use Orca's native installers with agent guidance. Existing installations and running runtimes are preserved; OS permissions, first-launch dialogs, and account sign-in remain manual.

See [security.md](security.md) and [validation.md](validation.md) for threat-model boundaries and test coverage.
