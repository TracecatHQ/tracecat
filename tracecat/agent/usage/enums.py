from enum import StrEnum


class AgentUsageKind(StrEnum):
    """What one ``agent_usage`` row measures."""

    LLM_CALL = "llm_call"
