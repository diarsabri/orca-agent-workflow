# Scope and security model

This kit is built for a **trusted local coordinator** operating a reviewed repository. Its controls prevent accidental overreach, branch self-tampering, stale reviews, and host-environment contamination—and it states its limits explicitly.

---

## 1. Approved spec, sandboxed workers & fixed backstop

Every delegated change starts from a user-approved, committed spec under `specs/`:
- **Intent & Invariant specs (`sandbox-worker`, default):** Define the objective, acceptance criteria, invariants, and verification commands. `sandbox-worker` runs Claude or Codex in an isolated worktree or Docker sandbox with host credentials stripped from the environment (blocking `.env*`, AWS/SSH/cloud keys, and provider tokens outside the worker's own CLI auth), letting the worker iterate against local tests before base-trusted `gate` and fresh review.
- **File-only scope (`--confinement file-broker`, opt-in):** When exact file confinement is required, the spec declares explicit `read`/`write` paths and the Claude MCP broker serves only those paths.
- **Fixed backstop:** Credentials (`.env*`, `.aws/`, `.ssh/`, `*.pem`, `*.key`), workflow controls (`.agents/`, `.claude/`, `.opencode/`, `AGENTS.md`, `CLAUDE.md`), ignored paths, and root-level Python modules that could shadow test tools are always blocked from file-broker writes and flagged during review.
- **Sensitive files:** Build, CI, gate, and deployment definitions are declared in the spec with a reason, tagged in the manifest, and explicitly audited in the complete diff during review.

---

## 2. Claude file-only broker & OS confinement

The Claude worker adapter strips normal tools and exposes only the frozen MCP file broker (`task_scope.py`). It is an **experimental capability arrangement**, not a universal OS sandbox:
- Recheck CLI flags and effective client behavior on each supported Claude Code version.
- Never fall back to an unrestricted session when preparation, probing, model selection, or lifecycle checks fail.

### POSIX enforcement
- Opens approved paths step-by-step using directory file descriptors (`dir_fd`) with `O_DIRECTORY | O_NOFOLLOW`, `O_NONBLOCK`, and `fstat` checks (`S_ISREG`, single hardlink) to block symlink, hardlink, and FIFO escapes.

### Windows enforcement
- Because Windows lacks POSIX `dir_fd` openat semantics, the broker rejects reparse points (symlinks, junctions, mount points) at every path component, rejects Windows-reinterpreted names (alternate data streams, drive-relative paths, device names, trailing dots/spaces), and verifies `GetFinalPathNameByHandleW` on the opened handle against the exact approved path.
- **Known Windows residual:** If another local process swaps a junction during the tiny window of a *new-file* open, an empty file may be created at the swapped target before refusal; no content is written and no existing file is read or modified. Workers cannot create reparse points.
- **Process & executable hygiene:** The supervisor assigns the client to a kill-on-close Job Object so revocation ends spawned broker processes (a child spawned in the instant before assignment only affects cleanup—every broker call fails once revoked). The broker calls only a native `orca.exe` (never `.cmd`/`.bat`, because `cmd.exe` re-parses arguments containing worker text), resolves Git/Docker/Claude strictly from absolute `PATH` entries outside the checkout, and hashes the prepared `claude` executable while explicitly rejecting `.cmd`/`.bat` shims (`claude.cmd`).

---

## 3. Codex & Gemini CLI review isolation

Independent non-Claude reviewers copy permitted inputs into a separate frozen review folder and run under isolated read-only settings:
- **Codex (`codex-review`, macOS/Linux):** Checks its saved local qualification receipt against the installed binary, profile, and adapter before launching. Qualification probes sample key denials and do **not** prove complete native-client isolation. Keep Codex implementation disabled until separately qualified.
- **Gemini CLI (`gemini-review`, macOS/Linux/Windows):** Qualifies and launches Gemini CLI with isolated read-only tool settings (`tools.core: []`) and verifies `gemini-session-metadata` evidence before `review-gate` accepts the run.
- **Review evaluation (`eval-review`):** Strips ground-truth labels and expected-finding metadata before invoking a reviewer on synthetic benchmark diffs, verifying label isolation before scoring.
- Copied reviewer inputs remain untrusted text.

---

## 4. Isolated Docker gates

The `gate` runner executes project checks inside a disposable local container:
- Runs with `--network=none`, `--read-only` rootfs, `--cap-drop=ALL`, `no-new-privileges`, no host bind mounts, and no forwarded host environment.
- Streams regular files from a Git-selected snapshot; ignored files and untracked host secrets are omitted, tracked `data/` and safe intra-repo relative symlinks are preserved, escaping symlinks are refused, and tracked secret-like paths emit a warning.
- Built-in presets (`stdlib`, `python-deps`, `node`) install dependencies strictly from manifests committed at the trusted `--base` ref. The trusted image **build** may access the network—always review `gates.dockerfile` and `gates.inputs` before building, and never trust an unreviewed worker-edited build definition.

---

## 5. Base-commit policy trust anchor

Policy is always loaded from a reviewed commit, never the unreviewed working tree:
- Each task manifest records `policy_base`, and `scope prepare` reads `.agents/workflow.json` via `git show <policy_base>:.agents/workflow.json` before freezing the policy into the bundle.
- `review-gate` reads policy at `--base` and refuses unless its own runtime version matches that base commit's pin.
- A feature branch that edits `.agents/workflow.json` or `.agents/workflow.py` therefore gains no authority until reviewed and merged.
- The runtime stays outside the checkout (or inside `.agents/runtime/`, which workers cannot write). `uvx` pins immutable PyPI versions (though not artifact hashes); teams requiring full line-by-line review should use `init --vendor`.

---

## 6. Dependency bootstrap boundaries

Orca bootstrap runs in the user's setup agent before any confined worker dispatch:
- Only explicit `adopt.py bootstrap --apply` installs or starts Orca (using the official Homebrew cask on macOS); preview and file adoption stay separate.
- Existing installations and running runtimes are preserved; uncertain outcomes are reported rather than retried. OS permissions, first-launch choices, and sign-in are never bypassed.

---

## 7. Explicit non-goals & reporting

This kit is **not** a multi-tenant service or a defense against hostile native clients, malicious local users, compromised host tools, or a dishonest coordinator:
- Local receipts and hashes are operator-controlled evidence, not cryptographic attestation.
- `review-gate` checks consistency, provenance, and successful completion; it cannot authenticate model authorship, prove a model read every line, or enforce GitHub branch protection.
- Keep `.tmp/`, provider histories, credentials, and qualification receipts local and uncommitted.
- Passing tests or reviews never grant deployment, data migration, provider activation, or scope expansion.

To report a security issue, avoid attaching transcripts or credentials to public issues; use the repository's private vulnerability reporting channel when available (see [SECURITY.md](../SECURITY.md)).
