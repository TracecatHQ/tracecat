"""Enumerations for agent LLM budgets and usage scopes."""

from __future__ import annotations

from enum import StrEnum


class AgentBudgetScope(StrEnum):
    """Resource scope a budget caps or a usage counter aggregates."""

    ORGANIZATION = "organization"
    CREDENTIAL = "credential"
    WORKSPACE = "workspace"
    AGENT_PRESET = "agent_preset"
    SESSION = "session"


class AgentBudgetPeriod(StrEnum):
    """Window over which a budget cap resets or accumulates."""

    MONTHLY = "monthly"
    CUMULATIVE = "cumulative"


class AgentBudgetAuthorLevel(StrEnum):
    """Authority level that owns a budget row."""

    ORG = "org"
    WORKSPACE = "workspace"
