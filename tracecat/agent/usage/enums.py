"""Enumerations for agent LLM usage scopes and periods."""

from __future__ import annotations

from enum import StrEnum


class AgentUsageScope(StrEnum):
    """Resource scope a usage counter aggregates."""

    ORGANIZATION = "organization"
    CREDENTIAL = "credential"
    WORKSPACE = "workspace"
    AGENT_PRESET = "agent_preset"
    SESSION = "session"


class AgentUsagePeriod(StrEnum):
    """Window a usage counter total covers."""

    MONTHLY = "monthly"
    CUMULATIVE = "cumulative"
