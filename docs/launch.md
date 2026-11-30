# Optional launch copy

Draft for the maintainer to edit and post on LinkedIn. Nothing in the tooling publishes it.

---

After 10 months of building real projects with coding agents (Claude Code, Codex, Gemini CLI, and Antigravity), I stopped worrying about prompt tricks and started engineering around the actual ways agent loops silently fail.

Four failure modes bit me repeatedly:

1. **A branch can quietly weaken its own rules.** If your workflow reads its config or test Dockerfile from the working tree, an agent branch can relax checks or policy before running them. Fix: read `.agents/workflow.json` and gate build inputs strictly from the reviewed base commit (`git show <base>:`), never the working tree.
2. **"Passing" AI reviews that didn't actually review the PR.** I kept seeing reviews pass on truncated diffs, stale commits after a late fix, or silent model fallbacks during quota limits. Fix: a revision-bound `review-gate` (and standalone `review` CLI) that freezes inputs, prefers a fresh reviewer from a *different* provider family (Claude, Codex, or cross-platform Gemini CLI), fails closed on stale SHAs or missing sensitive-file coverage, and pairs with `eval-review` to benchmark reviewer recall on labeled synthetic diffs.
3. **"Works on my host" passes hiding broken commits.** Host tests silently pick up `.env` files, untracked fixtures, and ambient dependencies. Fix: stream a clean Git snapshot into a disposable `--network=none`, read-only Docker container (`gate`) with built-in `stdlib`, `python-deps`, and `node` presets and zero host bind mounts or forwarded env.
4. **Uncertain dispatch retries spawning duplicate writers.** Retrying a timed-out launch or switching clients mid-task without verifying the first writer exited corrupts worktrees fast. Fix: non-retrying launch receipts, credential-scrubbed `sandbox-worker` runs, and a model-free JSONL transcript reader (`session-recover`) to inspect and safely hand off exact Claude/Codex sessions.

I've open-sourced the harness as **Orca Agent Workflow** — pure Python 3.11+ standard library, tested across macOS, Linux, and Windows, with 6 shared skills, a 3-path `--minimal` install mode, and an explicit threat model (including what it does *not* guarantee).

You don't need Orca (or any committed config files) to try it: `uvx orca-agent-workflow gate`, `review`, `eval-review`, and `decision-brief` all work standalone on any plain Git repo. Orca is optional when you want multi-worktree orchestration.

Repo & offline demo (no API keys needed): https://github.com/diarsabri/orca-agent-workflow

MIT licensed. Curious what silent failure modes others have hit running multi-agent loops in practice.
