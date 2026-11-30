# Optional launch copy

Draft for the maintainer to edit and post on LinkedIn. Nothing in the tooling publishes it.

---

After 10 months of building real projects with coding agents (Claude Code + Codex in Orca), I stopped worrying about prompt tricks and started engineering around the actual ways agent loops silently fail.

Four failure modes bit me repeatedly:

1. **A branch can quietly weaken its own rules.** If your workflow reads its config or test Dockerfile from the working tree, an agent branch can relax checks or policy before running them. Fix: read `.agents/workflow.json` and gate build inputs strictly from the reviewed base commit (`git show <base>:`), never the working tree.
2. **"Passing" AI reviews that didn't actually review the PR.** I kept seeing reviews pass on truncated diffs, stale commits after a late fix, or silent model fallbacks during quota limits. Fix: a revision-bound `review-gate` that freezes inputs, prefers a fresh reviewer from a *different* provider than the planner, and fails closed on stale SHAs, missing sensitive-file coverage, or incomplete runs.
3. **"Works on my host" passes hiding broken commits.** Host tests silently pick up `.env` files, untracked fixtures, and ambient dependencies. Fix: stream a clean Git snapshot into a disposable `--network=none`, read-only Docker container with zero bind mounts or forwarded host env.
4. **Uncertain dispatch retries spawning duplicate writers.** Retrying a timed-out launch or switching clients mid-task without verifying the first writer exited corrupts worktrees fast. Fix: non-retrying launch receipts plus a model-free JSONL transcript reader (`session-recover`) to inspect and safely hand off exact Claude/Codex sessions.

I've open-sourced the harness I extracted from those 10 months as **Orca Agent Workflow** — pure Python 3.11+ standard library, tested across macOS, Linux, and Windows, with 6 shared skills, a pinned CLI runtime, and an explicit threat model (including what it does *not* guarantee).

Even if you don't use Orca, feel free to borrow the patterns (`git show <base>:` policy anchoring, `review-gate`, or the model-free session recovery script) or tear apart the security model.

Repo & offline demo (no API keys needed): https://github.com/diarsabri/orca-agent-workflow

MIT licensed. Curious what silent failure modes others have hit running multi-agent loops in practice.
