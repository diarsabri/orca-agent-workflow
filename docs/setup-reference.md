# Setup reference

For a guided first run, see [Your first task](getting-started.md). Use this reference for individual setup choices.

## What bootstrap does

The included helper's `bootstrap` command prints a plan; `bootstrap --apply`
performs the supported dependency setup. It detects a ready runtime and reuses
it, avoiding upgrades/reinstalls. On macOS with Homebrew, it installs a missing
Orca through the official cask, which provides the app and CLI, then opens it when
needed with `orca open --json`. Readiness is checked again after changes. It does
not start an implementation/coordinator session or reset a running runtime.

Automatic installation currently covers macOS with an existing Homebrew. Other
platforms/install methods use [Orca's official installation guide](https://www.onorca.dev/docs/install)
and [GitHub Releases](https://github.com/stablyai/orca/releases/latest); the agent
can perform the appropriate supported installation within the request. The helper
reports remaining steps rather than pretending unsupported installs succeeded.
It does not install a new package manager or change account settings silently.

For an app installed without a PATH command, register the CLI through
**Settings → General → Orca CLI**, following the [official CLI guide](https://www.onorca.dev/docs/cli/overview).
System or GUI interaction may require the user. An unavailable runtime can also
mean sandbox/access issues; do not infer the app needs reinstalling or restarting.
Use the client's normal approval mechanism for read-only runtime access.

## Optional direct skill install

If Node/npm is available, this installs the setup skill into the current project:

```sh
npx skills add diarsabri/orca-agent-workflow --skill setup-orca-workflow --copy
```

Select your agent, then ask it to set up the workflow including Orca if missing.
If the session was already open, it can read the installed `SKILL.md` directly.
The Skills CLI installs instructions/helpers, not the whole application workflow;
the agent completes adoption next. Use `--copy` for regular files compatible with
the gate snapshot. Explicit `-g` makes the setup skill available across projects
instead; each target still gets a deliberate adoption.

Node/npm is optional with the temporary-checkout path. Git, uv and Python 3.11+ are
needed for the helper; the agent can arrange missing prerequisites. Claude Code is
required for the currently supported implementation worker, Codex can coordinate
and optionally review after qualification, and OpenCode can perform installation
without becoming a qualified confined worker. `--coordinator` selects the later
task provider, not the current setup agent. Inspect the selected profiles and installed provider binaries. Resolve missing
clients and actual provider preferences before claiming task readiness. A local
Docker engine runs gates.

## Existing repositories

The agent inspects repository instructions, code layout, meaningful checks and
Git status while arranging prerequisites. `prerequisites --check-runtime` remains
a read-only probe with upstream links. Repository preview/apply do not install
software; explicit bootstrap handles dependency changes. If Orca cannot be
installed or opened yet, configuration can proceed, but operational setup remains
incomplete.

The agent prepares adoption on a feature branch, preserving unrelated work and
using an isolated checkout when needed. Preview with the pinned `init` command
below. Applying the same options writes missing files and stages merge candidates
under `.tmp/orca-agent-workflow/merge/`. Review each candidate alongside the
existing project instructions. The installed runtime pin is in `.agents/workflow.json`.

The agent configures real project checks and the trusted gate runtime. A Lua
project may need Lua 5.1.5; a Node app needs its own runtime, package manager and
dependencies. The default image has only Python standard library, Git and make.
Runtime detection is not runtime validation. Model choices must match available
exact IDs, and scoped workers need their local probes/qualification before launch.

The agent validates the configuration and explains completed checks, remaining
prerequisites and proposed changes. Follow your repo's commit/PR authorization;
review and merge the adoption yourself. No Git hooks, account settings, provider
sessions, production operations or automatic kit upgrades are enabled by installing
this skill. The application's README and license remain its own; the kit's MIT
notice is installed separately in `.agents/LICENSE`.

For a new folder, review the generated files and establish a Git baseline before
starting task worktrees. Adopted applications own their configuration; updating the
setup skill does not overwrite it. Later upgrades need a reviewed migration.
A project on the earlier layout (`.agents/project.json`, `orchestration.json`,
`gates.json` and a copied `scripts/agents/` runtime) moves to the pinned runtime with
`migrate`: it previews, writes only with `--apply`, never deletes, and lists the
files that can then be removed. It also sets
`"reviewer_provider_differs_from_planner": "preferred"`, which `check` requires.

## Start a task

If you already have a Claude Code or Codex session open in the adopted project,
describe your task there. `AGENTS.md` selects the installed `start-task` skill for
substantive implementation. Explicit worker and reviewer assignments stay in
their own roles. Follow-ups go to the current coordinator.

If you want a first coordinator in a new Orca workspace before choosing a task,
check `python3 .agents/workflow.py start --help` from the clean, committed project.
When it lists `--wait-for-task`, run `python3 .agents/workflow.py start --wait-for-task`
once. Open the reported workspace and answer the coordinator's first question.
A repeated launch creates another workspace. To recover a missing reply, use the
Orca lookup commands below. If the installed candidate predates this option,
supply the task at launch using the command below.

Use a fresh session after first adoption, or ask the existing agent to read the
updated `AGENTS.md` and `start-task` skill once. This routing is agent instruction,
not a mandatory execution hook. Existing applications need a deliberate upgrade
to receive it; updating the setup skill alone does not change their instructions.

For an explicit new Orca workspace, run from the clean checkout whose commit
you want to build on. The launcher looks up the repository by its
main checkout and uses the calling checkout’s commit as the base.

```sh
python3 .agents/workflow.py start "Describe what you want to build or change"
```

If you still use 0.2.0, launch from the main checkout after it contains your
adoption commit.

Or run `python3 .agents/workflow.py start` and answer the task question. The helper checks local
launch prerequisites, registers a missing Orca project, and opens a fresh independent
worktree from the current committed checkout. It supplies the task and planning
instructions to your chosen coordinator. Repository setup hooks are skipped.
This starts a model session through your existing Orca/client account.

Discuss the goal and approve the draft spec. The coordinator establishes meaningful
checks/runtime and worker access, then handles scoped implementation, checks and
fresh review. You review and merge the resulting PR. See [the workflow](../.agents/WORKFLOW.md).

For the next step or a launch preview without calling Orca or a model:

```sh
python3 .agents/workflow.py status
python3 .agents/workflow.py start "Your task" --dry-run
```

Status checks configuration and local prerequisites, not account access, running
Orca or client qualification. If a launch reply is missing, recover the existing
session from Orca. Substitute the adopter's repository path and the exact checkout
path returned by the first command:

```sh
orca worktree list --repo path:/absolute/main-checkout --json
orca terminal list --worktree path:/absolute/checkout --json
```

Match the session to your task or handoff prompt before continuing in that
workspace. A second `start` creates a new worktree. If Orca supplies a retry
operation ID, follow its instructions to retry that specific launch.
To continue an existing task in another client, use handoff/recovery rather than
`start`, which requests a new task workspace.

## Optional Gemini 4 Neon planner (experimental)

A project can explicitly choose Gemini 4 Neon as its planner through Google's
official Antigravity CLI. Support is experimental until a live pilot passes, it
is off by default, and it never replaces the Claude or Codex coordinator.

1. **Install and sign in.** Install Google's Antigravity CLI (executable `agy`)
   and sign in with the account that holds the subscription. Follow
   [Google's setup guide](https://antigravity.google/docs/getting-started?tab=cli). The kit
   does not install it or change account settings.
2. **Discover the exact model ID.** Run `agy models` and use an ID that your
   signed-in CLI actually lists. The kit accepts only `gemini-4-neon-low`,
   `gemini-4-neon-medium`, `gemini-4-neon-high` and `gemini-4-neon-xhigh`, and
   only in the planner role. Aliases and unrelated model IDs are rejected.
3. **Opt in.** For a new project, pass the flag to `init`; it validates the ID
   before writing any file:

   ```sh
   orca-agent-workflow init --target ../my-project --coordinator claude \
     --antigravity-planner gemini-4-neon-high
   ```

   The generated `.agents/workflow.json` then has an enabled planner profile with
   agent `antigravity` and that exact model. An existing project adds the same
   profile to `roles.planner` through a reviewed configuration change. The
   installer reports when the existing configuration needs that edit. A proposed
   or disabled profile is not authority for review; the base policy must enable it.
4. **Keep a Claude or Codex coordinator.** `--coordinator antigravity` and an
   Antigravity `project.coordinator` are rejected. If `project.coordinator` is
   omitted, the launcher uses the first eligible Claude or Codex planner profile
   even when Neon is listed first. With only a Neon planner it reports that you
   need to add an eligible coordinator.
5. **Plan manually.** Open a terminal in the task's Orca workspace. For example:

   ```sh
   agy --mode=plan --model gemini-4-neon-high --settings '{"useG1Credits":false}'
   ```

   Confirm the effective model, plan mode, and tool permissions. Ask Neon to read
   `AGENTS.md` and the shared project instructions, then return a draft with
   proposed file scope, checks and unresolved decisions. The session override
   uses baseline quota only. [Google CLI settings](https://antigravity.google/docs/cli/reference#configuration-keys-settingsjson)
6. **Hand off.** Give the draft to the existing Claude or Codex coordinator. From
   that point the coordinator is responsible for execution: user approval of the
   spec, the commit, the scoped Claude implementer, trusted checks and a fresh
   independent review. Antigravity is never the implementer or reviewer.

Review can credit Neon as the planner only when the exact profile is enabled in
the trusted base policy. The model a session reports is client-reported evidence,
not a provider attestation. See the [compatibility notes](compatibility.md).

## Verify an Apple app on the coordinator host

Installer preview lists any top-level Xcode project or workspace, its shared
schemes, the test targets and test plans declared by those schemes, and common
dependency locks. Select the scheme and simulator for your project. Read the
project's dependency instructions and prepare required local build artifacts.
Pass their paths with repeatable `--requires` options, for example an ignored
XCFramework. Preview does not run Xcode or install dependencies.

Use a clean commit in a disposable or dedicated macOS checkout. Review the
application code, build phases, and dependency setup before running on the
host. Select an available simulator UUID from `xcrun simctl list devices available`.
The destination must use `platform=<platform> Simulator,id=<UUID>`. The host
check uses ad hoc signing so the simulator app keeps its entitlements.

```sh
python3 .agents/workflow.py native-check --container App.xcodeproj --scheme App \
  --destination 'platform=iOS Simulator,id=01234567-89AB-CDEF-0123-456789ABCDEF'
```

Keep the command under coordinator control. Record its JSON output with review
evidence. It reports the commit, Xcode, simulator, test counts, log and result
bundle paths. An unavailable simulator, missing prerequisite, build failure or
run with zero executed tests fails the host check. Portable checks still run
through the isolated Docker gate and have their own results.

## Manual setup or automation

From the parent directory of your project, preview the files the published version
will add, review the output, then apply the same setup:

```sh
uvx orca-agent-workflow@0.2.1 init --target ../my-project --coordinator codex
uvx orca-agent-workflow@0.2.1 init --target ../my-project --coordinator codex --apply
```

The Git-tag fallback is `uvx --from git+https://github.com/diarsabri/orca-agent-workflow@v0.2.1 orca-agent-workflow init`.
Add `--vendor --apply` to keep the runtime in the application.

It detects Python/Node projects and suggests checks without executing them; edit
exact models in `.agents/workflow.json` afterwards. `init` never replaces an existing
file: differing ones are listed for a semantic merge, with candidates under
`.tmp/orca-agent-workflow/merge/`. Add `--vendor` to keep the runtime in
`.agents/runtime/`. Generated projects use
their installed launcher; they do not need this repository beside them.

You can also pass a local candidate wheel with `uvx --from /absolute/path/to/candidate.whl orca-agent-workflow init`. To keep the runtime source with your application, add `--vendor`. Add `--opencode` for OpenCode commands or `--pre-push-hook` to include the optional protected-branch hook.

## Try the offline demo

From a checkout of the starter kit, run:

```sh
python3 examples/offline_demo.py
```

The demo creates a disposable project, shows which file edits a sample task allows, and prepares the inputs a reviewer would receive. It uses sample data and makes no model calls.
