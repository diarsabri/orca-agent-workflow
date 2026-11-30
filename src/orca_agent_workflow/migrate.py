"""Convert a project from the vendored v1 layout to the pinned runtime; never deletes files."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from orca_agent_workflow import __version__, install, task_scope

V1_PROJECT = ".agents/project.json"
V1_POLICY = ".agents/orchestration.json"
V1_GATES = ".agents/gates.json"
V1_SENSITIVE = "scripts/agents/sensitive.json"
V1_DOCKERFILE = "scripts/agents/gate_sandbox/Dockerfile"
# Files only the kit installed, now replaced by the pinned runtime. Listed, never deleted.
V1_KIT_ONLY = (
    "scaffold.py",
    "kit-files.json",
    ".agents/project.json",
    ".agents/orchestration.json",
    ".agents/gates.json",
    "specs/_TEMPLATE.md",
)
# Earlier installs also used these generic names; a project may own files called the same.
V1_MAYBE = (
    "workflow.py",
    "WORKFLOW.md",
    "scripts/check_docs.py",
    "scripts/scan_public.py",
    "docs/architecture.md",
    "docs/compatibility.md",
    "docs/security.md",
    "docs/validation.md",
    "docs/getting-started.md",
)
V1_RUNTIME = (
    "scripts/agents/task_scope.py",
    "scripts/agents/task_plan.py",
    "scripts/agents/review_gate.py",
    "scripts/agents/codex_review.py",
    "scripts/agents/check_sync.py",
    "scripts/agents/doctor.py",
    "scripts/agents/sensitive.json",
    "scripts/agents/gate_sandbox/run_gates.py",
    "scripts/agents/gate_sandbox/run_gates.sh",
    "tests/agents/__init__.py",
    "tests/agents/test_codex_review.py",
    "tests/agents/test_review_gate.py",
    "tests/agents/test_task_plan.py",
    "tests/agents/test_task_scope.py",
    "docs/agents/cross-provider.md",
    "docs/agents/task-permissions.md",
    "docs/agents/roles/implementer.md",
)
# Folders the kit shared with projects: other files there are the project's own.
V1_FOLDERS = ("scripts/agents", "tests/agents", "docs/agents")
# Folders containing v0.2 kit boilerplate when shrinking to minimal mode.
V2_BOILERPLATE_DIRS = (
    ".agents/docs",
    ".agents/skills",
    ".claude/skills",
    ".opencode/commands",
    ".agents/runtime",
)


def read(target: Path, relative: str) -> dict:
    return install.load(install.safe_path(target, relative))


def convert(target: Path) -> tuple[bytes, list[str]]:
    """The equivalent .agents/workflow.json, and what the conversion could not carry over."""
    policy = read(target, V1_POLICY)
    notes = []
    if install.safe_path(target, V1_PROJECT).is_file():
        project = read(target, V1_PROJECT)
    else:
        # Pilot layouts kept identity in the policy and checks in their own docs.
        project = {"name": target.name, "repository": policy.get("repository"), "checks": []}
        notes.append("no .agents/project.json: set project.name and project.checks")
    config = json.loads((install.TEMPLATE / "agents/workflow.json").read_text(encoding="utf-8"))
    config["runtime"]["version"] = __version__
    config["project"] = {
        key: project[key]
        for key in ("name", "repository", "stack", "checks", "coordinator")
        if key in project
    }
    if policy.get("repository") != project.get("repository"):
        notes.append("project.json and orchestration.json named different repositories")
    config["roles"] = policy["roles"]
    config["max_fix_rounds"] = policy.get("max_fix_rounds", 2)
    if policy.get("reviewer_provider_differs_from_planner") != "preferred":
        notes.append("reviewer_provider_differs_from_planner is now \"preferred\"")
    gates_path = install.safe_path(target, V1_GATES)
    stock = install.safe_path(target, V1_DOCKERFILE)
    if gates_path.is_file() or stock.is_file():
        gates = install.load(gates_path) if gates_path.is_file() else {"dockerfile": V1_DOCKERFILE}
        dockerfile = gates.get("dockerfile")
        default = install.PACKAGE / "gate.Dockerfile"
        candidate = install.safe_path(target, dockerfile) if dockerfile else None
        if candidate and candidate.is_file() and candidate.read_bytes() == default.read_bytes():
            dockerfile = None  # the starter image, now shipped with the runtime
        elif dockerfile and dockerfile.startswith("scripts/agents/"):
            notes.append(f"keep {dockerfile}: the gate image was customised")
        config["gates"] = {
            **config["gates"],
            "dockerfile": dockerfile,
            **{k: gates[k] for k in ("inputs", "timeout_seconds", "memory") if k in gates},
        }
    sensitive = install.safe_path(target, V1_SENSITIVE)
    if sensitive.is_file():
        defaults = set(task_scope.sensitive_patterns())
        patterns = install.load(sensitive).get("patterns", [])
        config["sensitive_patterns"] = [p for p in patterns if p.casefold() not in defaults]
    task_scope.load_config(json.dumps(config).encode())  # refuse anything the runtime can't read
    return (json.dumps(config, indent=2) + "\n").encode(), notes


def leftovers(target: Path, keep: set[str]) -> tuple[list[str], list[str]]:
    """Files the kit installed that are now unused, and other files in its shared folders."""
    known = [*V1_KIT_ONLY, *V1_RUNTIME, V1_DOCKERFILE]
    removable = [p for p in known if (target / p).is_file() and p not in keep]
    others = [p for p in V1_MAYBE if (target / p).is_file()]
    for folder in V1_FOLDERS:
        if (target / folder).is_dir():
            others += sorted(
                p.relative_to(target).as_posix()
                for p in (target / folder).rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
            )
    return removable, [p for p in others if p not in known and p not in keep]


def _template_matches(
    relative: str, source: Path, actual: bytes, pinned_version: str | None
) -> bool:
    """Return True only when actual bytes match the unmodified kit template."""
    raw = source.read_bytes()
    if actual == raw or actual == install.proposed(relative, source):
        return True
    if relative.endswith(".md") and isinstance(pinned_version, str) and pinned_version:
        rendered_pinned = raw.replace(
            (install.KIT_DOCS + "main/").encode(),
            f"{install.KIT_DOCS}v{pinned_version}/".encode(),
        )
        if actual == rendered_pinned:
            return True
    return False


def classify_v2_boilerplate(
    target: Path, keep: set[str], pinned_version: str | None
) -> tuple[list[str], list[str]]:
    """Classify installed v0.2 kit files into exact template matches vs user-modified/extra files."""
    minimal_set = set(install.MINIMAL_PATHS)
    template_map = {
        relative: source
        for relative, source in install.template_files(("opencode", "pre-push-hook")).items()
        if relative not in minimal_set
    }
    runtime_map = install.runtime_files()
    removable: list[str] = []
    review_before_removing: list[str] = []
    seen: set[str] = set()

    for relative, source in sorted(template_map.items()):
        if relative in keep:
            continue
        path = install.safe_path(target, relative)
        if not path.is_file():
            continue
        seen.add(relative)
        if _template_matches(relative, source, path.read_bytes(), pinned_version):
            removable.append(relative)
        else:
            review_before_removing.append(relative)

    for relative, source in sorted(runtime_map.items()):
        if relative in keep:
            continue
        path = install.safe_path(target, relative)
        if not path.is_file():
            continue
        seen.add(relative)
        if path.read_bytes() == source.read_bytes():
            removable.append(relative)
        else:
            review_before_removing.append(relative)

    for folder in V2_BOILERPLATE_DIRS:
        folder_path = install.safe_path(target, folder)
        if not folder_path.is_dir():
            continue
        for entry in sorted(folder_path.rglob("*")):
            if entry.is_symlink() or not entry.is_file():
                continue
            if "__pycache__" in entry.parts or entry.suffix == ".pyc":
                continue
            relative = entry.relative_to(target).as_posix()
            if relative in seen or relative in keep or relative in minimal_set:
                continue
            seen.add(relative)
            review_before_removing.append(relative)

    return sorted(removable), sorted(review_before_removing)


def plan_minimal(target: Path) -> tuple[list[dict], list[str], dict, str | None]:
    """Plan shrinking an existing v0.2 project to minimal mode without deleting files."""
    config_path = install.safe_path(target, task_scope.CONFIG)
    if not config_path.is_file():
        raise ValueError(
            f"No {task_scope.CONFIG} found; use init --minimal for a new project "
            "or migrate without --minimal for v1"
        )
    original_config = config_path.read_bytes()
    parsed = task_scope.load_config(original_config)
    pinned_version = parsed["runtime"].get("version")
    updated = json.loads(original_config.decode("utf-8"))
    updated["runtime"]["package"] = "orca-agent-workflow"
    updated["runtime"]["version"] = __version__
    updated["runtime"]["install_mode"] = "minimal"
    updated_bytes = (json.dumps(updated, indent=2) + "\n").encode("utf-8")
    task_scope.load_config(updated_bytes)

    notes: list[str] = []
    if parsed["runtime"].get("install_mode") == "minimal" and pinned_version == __version__:
        notes.append("project is already configured for minimal mode")
    elif pinned_version and pinned_version != __version__:
        notes.append(f"updated runtime.version pin from {pinned_version} to {__version__}")

    operations: list[dict] = [
        {
            "path": task_scope.CONFIG,
            "action": "unchanged" if original_config == updated_bytes else "update",
            "data": updated_bytes,
            "original": original_config,
            "executable": False,
        }
    ]

    gitignore_path = install.safe_path(target, ".gitignore")
    if gitignore_path.exists() and not gitignore_path.is_file():
        raise ValueError("Expected a regular file: .gitignore")
    gitignore_orig = gitignore_path.read_bytes() if gitignore_path.is_file() else None
    if gitignore_orig is None:
        gi_action = "create"
        gi_data = install.MINIMAL_GITIGNORE
    else:
        gi_data = install.append_missing_lines(gitignore_orig, install.MINIMAL_GITIGNORE)
        gi_action = "unchanged" if gi_data == gitignore_orig else "append-rules"
    operations.append(
        {
            "path": ".gitignore",
            "action": gi_action,
            "data": gi_data,
            "original": gitignore_orig,
            "executable": False,
        }
    )

    agents_path = install.safe_path(target, "AGENTS.md")
    if agents_path.exists() and not agents_path.is_file():
        raise ValueError("Expected a regular file: AGENTS.md")
    agents_orig = agents_path.read_bytes() if agents_path.is_file() else None
    agents_proposed = install.render_minimal_agents_md()
    if agents_orig is None:
        agents_action = "create"
    elif agents_orig == agents_proposed:
        agents_action = "unchanged"
    else:
        agents_action = "merge"
    operations.append(
        {
            "path": "AGENTS.md",
            "action": agents_action,
            "data": agents_proposed,
            "original": agents_orig,
            "executable": False,
        }
    )
    return operations, notes, updated, pinned_version


def apply_minimal(target: Path, operations: list[dict]) -> None:
    """Apply minimal migration edits without deleting any project files."""
    install_ops = []
    for operation in operations:
        if operation["action"] == "update":
            path = install.safe_path(target, operation["path"])
            if path.read_bytes() != operation["original"]:
                raise ValueError(f"File changed after preflight: {path}")
            descriptor = os.open(path, install.open_flags(path, os.O_WRONLY | os.O_TRUNC))
            with os.fdopen(descriptor, "wb") as output:
                output.write(operation["data"])
        else:
            install_ops.append(operation)
    if install_ops:
        install.apply(target, install_ops)


def main() -> int:
    parser = argparse.ArgumentParser(prog="orca-agent-workflow migrate", description=__doc__)
    parser.add_argument("--target", type=Path, default=Path("."), help="Project folder")
    parser.add_argument("--apply", action="store_true", help="Write; without it, only preview")
    parser.add_argument(
        "--vendor", action="store_true", help="Copy the runtime into .agents/runtime/"
    )
    parser.add_argument(
        "--minimal",
        action="store_true",
        help="Shrink an existing v0.2 project to minimal mode without deleting files",
    )
    args = parser.parse_args()
    try:
        if args.target.is_symlink():
            raise ValueError("The target itself cannot be a symlink")
        target = args.target.expanduser().resolve()
        if target.exists() and not target.is_dir():
            raise ValueError("Target must be a directory")
        if args.minimal:
            if args.vendor:
                raise ValueError("--minimal cannot be combined with --vendor")
            operations, notes, updated, pinned_version = plan_minimal(target)
            if args.apply:
                apply_minimal(target, operations)
            gates = updated.get("gates") if isinstance(updated.get("gates"), dict) else {}
            raw_inputs = gates.get("inputs")
            gate_inputs = raw_inputs if isinstance(raw_inputs, list) else []
            keep = {gates.get("dockerfile"), *gate_inputs} - {None}
            removable, review_before_removing = classify_v2_boilerplate(
                target, keep, pinned_version
            )
            merges = [op["path"] for op in operations if op["action"] == "merge"]
            report = {
                "target": str(target),
                "version": __version__,
                "install_mode": "minimal",
                "applied": args.apply,
                "files": [{"path": op["path"], "action": op["action"]} for op in operations],
                "requires_merge": merges,
                "notes": notes,
                "removable": removable,
                "review_before_removing": review_before_removing,
                "plugin_hints": install.PLUGIN_HINTS,
                "next": (
                    f"Merge any listed files (candidates in {install.MERGE_FOLDER}/), "
                    "install workflow skills per user (see plugin_hints), "
                    "delete removable files once nothing custom remains, "
                    f"run uvx orca-agent-workflow@{__version__} check, and commit."
                    if args.apply
                    else "Nothing written. Re-run with --minimal --apply to migrate to minimal mode."
                ),
            }
            print(json.dumps(report, indent=2))
            return 0
        if (target / task_scope.CONFIG).is_file():
            raise ValueError(
                f"{task_scope.CONFIG} exists already; use init to add missing files "
                "or migrate --minimal to shrink to minimal mode"
            )
        if not (target / V1_POLICY).is_file():
            raise ValueError("No v1 configuration (.agents/orchestration.json)")
        config, notes = convert(target)
        options = argparse.Namespace(
            opencode=(target / ".opencode/commands").is_dir(),
            pre_push_hook=(target / ".githooks/pre-push").is_file(),
            vendor=args.vendor,
        )
        operations = install.plan(target, options, config)
        if args.apply:
            install.apply(target, operations)
        gates = json.loads(config)["gates"]
        keep = {gates["dockerfile"], *gates.get("inputs", [])} - {None}
        removable, unrecognised = leftovers(target, keep)
        report = {
            "target": str(target),
            "version": __version__,
            "applied": args.apply,
            "files": [{"path": op["path"], "action": op["action"]} for op in operations],
            "requires_merge": [op["path"] for op in operations if op["action"] == "merge"],
            "notes": notes,
            "removable": removable,
            "review_before_removing": unrecognised,
            "next": (
                "Merge the listed files (candidates in "
                f"{install.MERGE_FOLDER}/), delete the removable files once nothing of "
                "yours remains in them, run python3 .agents/workflow.py check, and commit."
                if args.apply
                else "Nothing written. Re-run with --apply to migrate."
            ),
        }
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"migrate: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
