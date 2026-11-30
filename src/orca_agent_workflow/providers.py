"""Extensible provider adapter registry, role capability rules, and exact model validation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from orca_agent_workflow import executables

VALID_ROLES: frozenset[str] = frozenset({"coordinator", "planner", "implementer", "reviewer"})

# Exact, versioned model IDs only; bare aliases (such as "opus", "gpt", "latest",
# "default", "auto") and shell metacharacters never qualify.
CLAUDE_MODEL_PATTERN = re.compile(
    r"claude-(?:[a-z]+-\d+(?:[.-]\d+)*|\d+(?:[.-]\d+)*-[a-z]+(?:-\d+)*)(?:\[\d+[km]\])?",
    re.ASCII,
)
CODEX_MODEL_PATTERN = re.compile(
    r"(?:gpt-\d+(?:\.\d+)*[a-z]?|o\d+)(?:-(?!(?:latest|default|auto)\b)[a-z0-9]+)*",
    re.ASCII,
)
GEMINI_MODEL_PATTERN = re.compile(
    r"gemini-\d+(?:\.\d+)*(?:-(?!(?:latest|default|auto)\b)[a-z0-9]+)+",
    re.ASCII,
)
ANTIGRAVITY_PLANNER_PATTERN = re.compile(
    r"gemini-4-neon-(?:low|medium|high|xhigh)",
    re.ASCII,
)
_NEVER_MATCH_PATTERN = re.compile(r"(?!)", re.ASCII)


@dataclass(frozen=True)
class ProviderAdapter:
    """Metadata, role capabilities, model validation, and executable resolution for a provider."""

    name: str
    roles: frozenset[str]
    model_pattern: re.Pattern[str]
    binary_name: str | None = None
    model_evidence: str | None = None
    requires_qualification: bool = False
    role_model_patterns: dict[str, re.Pattern[str]] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Provider name must be a non-empty string")
        if not isinstance(self.roles, frozenset):
            object.__setattr__(self, "roles", frozenset(self.roles))
        unknown_roles = self.roles - VALID_ROLES
        if unknown_roles:
            raise ValueError(f"Unknown provider roles: {', '.join(sorted(unknown_roles))}")
        if not isinstance(self.model_pattern, re.Pattern):
            raise TypeError("model_pattern must be a compiled re.Pattern")
        if self.role_model_patterns is not None:
            bad_roles = set(self.role_model_patterns) - VALID_ROLES
            if bad_roles:
                raise ValueError(
                    f"Unknown roles in role_model_patterns: {', '.join(sorted(bad_roles))}"
                )
            for role, pattern in self.role_model_patterns.items():
                if not isinstance(pattern, re.Pattern):
                    raise TypeError(
                        f"role_model_patterns[{role!r}] must be a compiled re.Pattern"
                    )
            object.__setattr__(self, "role_model_patterns", dict(self.role_model_patterns))

    def supports_role(self, role: str) -> bool:
        return isinstance(role, str) and role in self.roles

    def supports_model(self, model: Any, *, role: str | None = None) -> bool:
        if not isinstance(model, str):
            return False
        if role is not None:
            if not self.supports_role(role):
                return False
            if self.role_model_patterns and role in self.role_model_patterns:
                return self.role_model_patterns[role].fullmatch(model) is not None
        return self.model_pattern.fullmatch(model) is not None

    def resolve_executable(
        self, root: Path | None = None, *, windows: bool | None = None
    ) -> str:
        if not self.binary_name:
            raise ValueError(f"Provider {self.name!r} has no configured CLI executable")
        if self.binary_name == "claude":
            return executables.claude_executable(root, windows=windows)
        return executables.host_executable(self.binary_name, root, windows=windows)


PROVIDERS: dict[str, ProviderAdapter] = {}


def register_provider(adapter: ProviderAdapter, *, replace: bool = False) -> None:
    """Register a ProviderAdapter in the global registry."""
    if not isinstance(adapter, ProviderAdapter):
        raise TypeError("adapter must be a ProviderAdapter")
    if adapter.name in PROVIDERS and not replace:
        raise ValueError(f"Provider {adapter.name!r} is already registered")
    PROVIDERS[adapter.name] = adapter


def unregister_provider(name: str) -> ProviderAdapter | None:
    """Remove and return a registered provider by name, or None if absent."""
    return PROVIDERS.pop(name, None)


@contextmanager
def temporary_provider(
    adapter: ProviderAdapter, *, replace: bool = False
) -> Iterator[ProviderAdapter]:
    """Register a provider for the duration of a block and restore previous state afterward."""
    previous = PROVIDERS.get(adapter.name)
    if previous is not None and not replace:
        raise ValueError(f"Provider {adapter.name!r} is already registered")
    PROVIDERS[adapter.name] = adapter
    try:
        yield adapter
    finally:
        if previous is None:
            PROVIDERS.pop(adapter.name, None)
        else:
            PROVIDERS[adapter.name] = previous


def get_provider(name: Any) -> ProviderAdapter | None:
    """Return the registered ProviderAdapter for name, or None."""
    if not isinstance(name, str):
        return None
    return PROVIDERS.get(name)


def list_providers(*, role: str | None = None) -> list[ProviderAdapter]:
    """Return registered providers, optionally filtered to those supporting role."""
    if role is None:
        return list(PROVIDERS.values())
    return [adapter for adapter in PROVIDERS.values() if adapter.supports_role(role)]


def coordinator_agents() -> tuple[str, ...]:
    """Return names of all registered providers capable of acting as coordinator."""
    return tuple(adapter.name for adapter in list_providers(role="coordinator"))


def exact_model(agent: Any, model: Any, *, role: str | None = None) -> bool:
    """Validate that model is an exact, versioned ID accepted by agent (and optional role)."""
    adapter = get_provider(agent)
    if adapter is None:
        return False
    return adapter.supports_model(model, role=role)


def select_reviewer(
    policy: dict[str, Any],
    *,
    planner_agent: str | None = None,
    preferred_agent: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Choose an enabled exact reviewer profile and an optional fallback hint.

    Preference order:
    1. An enabled exact reviewer matching ``preferred_agent``, when explicitly requested.
    2. An enabled exact reviewer from a provider different from ``planner_agent``
       (unless ``planner_agent`` is None or ``"human"``).
    3. An enabled exact same-provider reviewer, accompanied by a fallback hint.
    4. ``(None, None)`` when no enabled exact reviewer profile exists.
    """
    if not isinstance(policy, dict):
        return None, None
    roles = policy.get("roles")
    if not isinstance(roles, dict):
        return None, None
    profiles = roles.get("reviewer")
    if not isinstance(profiles, list):
        return None, None
    allowed = [
        profile
        for profile in profiles
        if isinstance(profile, dict)
        and profile.get("enabled") is True
        and exact_model(profile.get("agent"), profile.get("model"), role="reviewer")
    ]
    if not allowed:
        return None, None

    avoid_agent = planner_agent if planner_agent and planner_agent != "human" else None
    has_cross_provider = bool(avoid_agent and any(p["agent"] != avoid_agent for p in allowed))

    if preferred_agent is not None:
        preferred = next((p for p in allowed if p["agent"] == preferred_agent), None)
        if preferred is not None:
            if avoid_agent and preferred["agent"] == avoid_agent:
                if has_cross_provider:
                    return (
                        preferred,
                        "same-provider reviewer selected while another provider is enabled; "
                        "record a cross_provider_fallback reason",
                    )
                return preferred, "no cross-provider reviewer enabled"
            return preferred, None

    if avoid_agent is not None:
        cross = next((p for p in allowed if p["agent"] != avoid_agent), None)
        if cross is not None:
            return cross, None
        return allowed[0], "no cross-provider reviewer enabled"

    return allowed[0], None


def _register_builtin_providers() -> None:
    register_provider(
        ProviderAdapter(
            name="claude",
            roles=frozenset({"coordinator", "planner", "implementer", "reviewer"}),
            model_pattern=CLAUDE_MODEL_PATTERN,
            binary_name="claude",
            model_evidence="claude-launch-receipt",
            requires_qualification=False,
        )
    )
    register_provider(
        ProviderAdapter(
            name="codex",
            roles=frozenset({"coordinator", "planner", "reviewer"}),
            model_pattern=CODEX_MODEL_PATTERN,
            binary_name="codex",
            model_evidence="codex-session-turn-context",
            requires_qualification=True,
        )
    )
    register_provider(
        ProviderAdapter(
            name="antigravity",
            roles=frozenset({"planner"}),
            model_pattern=_NEVER_MATCH_PATTERN,
            binary_name="agy",
            model_evidence="client-reported",
            requires_qualification=False,
            role_model_patterns={"planner": ANTIGRAVITY_PLANNER_PATTERN},
        )
    )
    register_provider(
        ProviderAdapter(
            name="gemini",
            roles=frozenset({"planner", "reviewer"}),
            model_pattern=GEMINI_MODEL_PATTERN,
            binary_name="gemini",
            model_evidence="gemini-session-metadata",
            requires_qualification=True,
        )
    )


_register_builtin_providers()
