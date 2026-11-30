#!/usr/bin/env python3
"""Check the project's workflow contract without calling a model or changing settings."""

import sys
from pathlib import Path

from orca_agent_workflow import __version__, providers, task_scope


def _read_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def check(root: Path) -> list[str]:
    problems = []
    try:
        config = task_scope.load_config((root / task_scope.CONFIG).read_bytes())
        policy = task_scope.roles_policy(config)
        pinned = config["runtime"].get("version")
        if config["runtime"].get("package") != "orca-agent-workflow" or not pinned:
            problems.append("runtime must pin an orca-agent-workflow version")
        elif pinned != __version__:
            problems.append(f"Runtime {__version__} differs from the pinned {pinned}")
        install_mode = config["runtime"].get("install_mode", "full")
        if install_mode not in ("full", "minimal"):
            problems.append('runtime.install_mode must be "full" or "minimal"')
        checks = config["project"].get("checks", [])
        if not isinstance(checks, list) or any(
            not isinstance(command, str) or not command.strip() for command in checks
        ):
            problems.append("project.checks must be a list of non-empty commands")
        if policy.get("reviewer_provider_differs_from_planner") != "preferred":
            problems.append('reviewer_provider_differs_from_planner must be "preferred"')
        for role in ("planner", "implementer", "reviewer"):
            profiles = policy.get("roles", {}).get(role)
            if not isinstance(profiles, list):
                problems.append(f"Missing role: {role}")
                continue
            for profile in profiles:
                if not isinstance(profile, dict):
                    problems.append(f"Invalid {role} profile: expected an object")
                    continue
                if profile.get("enabled") is not True:
                    if (
                        role == "implementer"
                        and profile.get("agent") != "claude"
                        and profile.get("enabled")
                    ):
                        problems.append(
                            "Only the qualified Claude file-only implementer is supported"
                        )
                    continue
                agent = profile.get("agent")
                model = profile.get("model")
                adapter = providers.get_provider(agent)
                if adapter is not None and not adapter.supports_role(role):
                    if adapter.name == "antigravity":
                        problems.append(
                            f"Antigravity supports planning only and cannot be an enabled {role}"
                        )
                        continue
                    if role == "implementer":
                        if not adapter.supports_model(model):
                            problems.append(f"Enabled {role} requires an exact model ID")
                        problems.append(
                            "Only the qualified Claude file-only implementer is supported"
                        )
                        continue
                    problems.append(f"Provider {adapter.name!r} does not support role {role!r}")
                    continue
                if not providers.exact_model(agent, model, role=role):
                    problems.append(f"Enabled {role} requires an exact model ID")
                if role == "implementer" and adapter is None:
                    problems.append("Only the qualified Claude file-only implementer is supported")
        if install_mode == "minimal":
            agents_md = root / "AGENTS.md"
            if not agents_md.is_file():
                problems.append("Missing workflow file: AGENTS.md")
            else:
                agents_text = _read_text(agents_md)
                if agents_text is None or (
                    ".agents/workflow.json" not in agents_text
                    and "orca-agent-workflow" not in agents_text
                ):
                    problems.append(
                        "AGENTS.md must reference the workflow contract "
                        "(.agents/workflow.json or orca-agent-workflow)"
                    )
            return problems
        if install_mode != "full":
            return problems
        skills = (
            "start-task",
            "spec-and-delegate",
            "review-pr",
            "project-handoff",
            "session-recover",
        )
        for skill in skills:
            canonical = root / f".agents/skills/{skill}/SKILL.md"
            adapter = root / f".claude/skills/{skill}/SKILL.md"
            command = root / f".opencode/commands/{skill}.md"
            if not canonical.is_file():
                problems.append(f"Missing shared skill: {skill}")
            adapter_text = _read_text(adapter)
            if adapter_text is None or f".agents/skills/{skill}/SKILL.md" not in adapter_text:
                problems.append(f"Claude adapter drift: {skill}")
            # OpenCode commands are optional; once installed they must stay thin.
            if (root / ".opencode/commands").is_dir():
                command_text = _read_text(command)
                if command_text is None or f".agents/skills/{skill}/SKILL.md" not in command_text:
                    problems.append(f"OpenCode command drift: {skill}")
        agents_md = root / "AGENTS.md"
        if not agents_md.is_file():
            problems.append("Missing workflow file: AGENTS.md")
        else:
            agents_text = _read_text(agents_md)
            if agents_text is None or ".agents/skills/start-task/SKILL.md" not in agents_text:
                problems.append(
                    "AGENTS.md must route substantive tasks to the shared start-task skill"
                )
        claude_md = root / "CLAUDE.md"
        if not claude_md.is_file():
            problems.append("Missing workflow file: CLAUDE.md")
        else:
            claude_text = _read_text(claude_md)
            if claude_text is None or "@AGENTS.md" not in claude_text:
                problems.append("CLAUDE.md must import the shared contract")
        for path in (
            ".agents/workflow.py",
            ".agents/WORKFLOW.md",
            ".agents/docs/roles/implementer.md",
            ".agents/skills/spec-and-delegate/references/spec-template.md",
        ):
            if not (root / path).is_file():
                problems.append(f"Missing workflow file: {path}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problems.append(f"Invalid workflow configuration: {exc}")
    return problems


def main() -> int:
    root = task_scope.project_folder()
    problems = check(root)
    for problem in problems:
        print("workflow-check: " + problem, file=sys.stderr)
    if not problems:
        mode = "full"
        try:
            config = task_scope.load_config((root / task_scope.CONFIG).read_bytes())
            mode = config["runtime"].get("install_mode", "full")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if mode == "minimal":
            print("workflow-check: OK (minimal mode: shared contract and roles)")
        else:
            print("workflow-check: OK (shared contract, roles, and thin adapters)")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
