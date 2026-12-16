"""Chat-related constants shared across services."""

APPROVAL_REQUEST_HEADER = "Approvals required"
"""Marker text used in assistant messages that defer tool calls for approval."""

APPROVAL_DATA_PART_TYPE = "data-approval-request"
"""UI data part identifier for approval request payloads."""

COMPACTION_DATA_PART_TYPE = "data-compaction"
"""UI data part identifier for transient compaction status payloads."""

CANCELLED_DATA_PART_TYPE = "data-cancelled"
"""UI data part identifier for turn-cancelled notice payloads."""

USER_MESSAGE_DATA_PART_TYPE = "data-user-message"
"""UI data part identifier for a user message that joined the running turn."""

CHANNEL_MESSAGE_DATA_PART_TYPE = "data-channel-message"
"""UI data part identifier for a channel message's sender, forwards and thread."""

AGENT_CHUNK_DATA_PART_TYPE = "data-agent-chunk"
"""UI data part identifier for transient child-session UI chunks."""

PEER_MESSAGE_DATA_PART_TYPE = "data-peer-message"
"""UI data part identifier for an agent-to-agent peer message (never a user prompt)."""

PEER_NOTICE_DATA_PART_TYPE = "data-peer-notice"
"""UI data part identifier for a collapsed agent peer completion notice."""
