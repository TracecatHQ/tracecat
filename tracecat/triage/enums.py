"""Enums for agentic case triage."""

from enum import StrEnum


class TriageStatus(StrEnum):
    """Lifecycle of the triage run for one case."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TriageTrigger(StrEnum):
    """What started a triage run."""

    CASE_CREATED = "case_created"
    PAYLOAD_CHANGED = "payload_changed"
    ANALYST_HYPOTHESIS = "analyst_hypothesis"


class HypothesisKind(StrEnum):
    """Which side of the verdict a hypothesis argues for."""

    MALICIOUS = "malicious"
    BENIGN = "benign"


class HypothesisStatus(StrEnum):
    OPEN = "open"
    """An analyst hypothesis no triage run has answered yet."""
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class HypothesisSource(StrEnum):
    """Who authored a hypothesis."""

    AGENT = "agent"
    ANALYST = "analyst"


class ToolCallStance(StrEnum):
    """How a cited tool call bears on its hypothesis."""

    SUPPORTS = "supports"
    REFUTES = "refutes"


class ToolCallStatus(StrEnum):
    """Where a recorded tool call stands."""

    RUNNING = "running"
    """Started; no result yet. Also a call whose run ended before it returned."""
    COMPLETED = "completed"
    FAILED = "failed"
    """The tool raised; ``error`` says why."""


class ToolCallKind(StrEnum):
    """Where a tool the agent called comes from."""

    REGISTRY_ACTION = "registry_action"
    MCP_TOOL = "mcp_tool"
    INTERNAL = "internal"
    BUILTIN = "builtin"
    """A tool of the agent harness itself, run in its sandbox: Bash, Read,
    Grep and the like. Its result is the agent's own transform of data it
    already fetched, not a read of an outside system."""


class ToolResultKind(StrEnum):
    """The shape of a stored tool result."""

    TABLE = "table"
    """A list of records: ``result`` is a list of objects."""
    OBJECT = "object"
    """A single JSON object."""
    TEXT = "text"
    """Plain text: ``result`` is a string."""
    LIST = "list"
    """A list whose items are not all objects, such as a list of strings."""
    SCALAR = "scalar"
    """A number or a boolean."""
    EMPTY = "empty"
    """Nothing: no result yet, a failed call, null, or an empty list."""


class ToolInputSource(StrEnum):
    """Who chose the argument shown as a tool call's query or input."""

    MODEL = "model"
    """The triage agent named the argument in its final answer."""
    FALLBACK = "fallback"
    """Picked by rule from the stored arguments."""


class MitreTactic(StrEnum):
    """The 15 MITRE ATT&CK Enterprise tactics, by Sigma tag name."""

    RECONNAISSANCE = "reconnaissance"
    RESOURCE_DEVELOPMENT = "resource_development"
    INITIAL_ACCESS = "initial_access"
    EXECUTION = "execution"
    PERSISTENCE = "persistence"
    PRIVILEGE_ESCALATION = "privilege_escalation"
    STEALTH = "stealth"
    DEFENSE_IMPAIRMENT = "defense_impairment"
    CREDENTIAL_ACCESS = "credential_access"
    DISCOVERY = "discovery"
    LATERAL_MOVEMENT = "lateral_movement"
    COLLECTION = "collection"
    COMMAND_AND_CONTROL = "command_and_control"
    EXFILTRATION = "exfiltration"
    IMPACT = "impact"


class TriageEvalOutcome(StrEnum):
    """How the triage verdict of a case compares with its final verdict."""

    CORRECT = "correct"
    """Reviewed, and the final verdict equals the triage verdict."""
    INCORRECT = "incorrect"
    """Reviewed, and the final verdict differs from the triage verdict."""
    OVERRIDDEN = "overridden"
    """An analyst changed the verdict after triage gave its verdict."""
    NOT_REVIEWED = "not_reviewed"
    """No analyst has overridden the verdict or closed the case."""


class EntityType(StrEnum):
    """What kind of thing an entity of a triaged case is."""

    HOST = "host"
    USER = "user"
    IP = "ip"
    DOMAIN = "domain"
    URL = "url"
    EMAIL = "email"
    HASH = "hash"
    FILE = "file"
    PROCESS = "process"
    OTHER = "other"


class EntityRole(StrEnum):
    """The part an entity plays in the case."""

    AFFECTED = "affected"
    ATTACKER = "attacker"
    RELATED = "related"


class EntitySource(StrEnum):
    """Where an entity's value was read from."""

    PAYLOAD = "payload"
    TOOL_CALL = "tool_call"


class ToolCallPart(StrEnum):
    """The stored half of a tool call an entity's value sits in."""

    ARGUMENTS = "arguments"
    RESULT = "result"


class CaseWriteField(StrEnum):
    """A case field triage fills in from the final answer."""

    DESCRIPTION = "description"
    SEVERITY = "severity"
    PRIORITY = "priority"
