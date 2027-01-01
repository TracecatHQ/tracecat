"""Enums for agentic case triage."""

from enum import StrEnum


# Lifecycle of the triage run for one case.
class TriageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


# What started a triage run.
class TriageTrigger(StrEnum):
    CASE_CREATED = "case_created"
    PAYLOAD_CHANGED = "payload_changed"
    ANALYST_HYPOTHESIS = "analyst_hypothesis"


# Which side of the verdict a hypothesis argues for.
class HypothesisKind(StrEnum):
    MALICIOUS = "malicious"
    BENIGN = "benign"


class HypothesisStatus(StrEnum):
    OPEN = "open"
    """An analyst hypothesis no triage run has answered yet."""
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


# Who authored a hypothesis.
class HypothesisSource(StrEnum):
    AGENT = "agent"
    ANALYST = "analyst"


# Where a known-hypothesis card comes from.
class HypothesisCardSource(StrEnum):
    BUILTIN = "builtin"
    CUSTOM = "custom"


# Severity level of a hypothesis card, matching Sigma rule levels.
class HypothesisCardLevel(StrEnum):
    INFORMATIONAL = "informational"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


# How a cited tool call bears on its hypothesis.
class ToolCallStance(StrEnum):
    SUPPORTS = "supports"
    REFUTES = "refutes"


# Where a recorded tool call stands.
class ToolCallStatus(StrEnum):
    RUNNING = "running"
    """Started; no result yet. Also a call whose run ended before it returned."""
    COMPLETED = "completed"
    FAILED = "failed"
    """The tool raised; ``error`` says why."""


# Where a tool the agent called comes from.
class ToolCallKind(StrEnum):
    REGISTRY_ACTION = "registry_action"
    MCP_TOOL = "mcp_tool"
    INTERNAL = "internal"
    BUILTIN = "builtin"
    """A tool of the agent harness itself, run in its sandbox: Bash, Read,
    Grep and the like. Its result is the agent's own transform of data it
    already fetched, not a read of an outside system."""


# The shape of a stored tool result.
class ToolResultKind(StrEnum):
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


# Who chose the argument shown as a tool call's query or input.
class ToolInputSource(StrEnum):
    MODEL = "model"
    """The triage agent named the argument in its final answer."""
    FALLBACK = "fallback"
    """Picked by rule from the stored arguments."""


# The 15 MITRE ATT&CK Enterprise tactics, by Sigma tag name.
class MitreTactic(StrEnum):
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


# How the triage verdict of a case compares with its final verdict.
class TriageEvalOutcome(StrEnum):
    CORRECT = "correct"
    """Reviewed, and the final verdict equals the triage verdict."""
    INCORRECT = "incorrect"
    """Reviewed, and the final verdict differs from the triage verdict."""
    OVERRIDDEN = "overridden"
    """An analyst changed the verdict after triage gave its verdict."""
    NOT_REVIEWED = "not_reviewed"
    """No analyst has overridden the verdict or closed the case."""


# What kind of thing an entity of a triaged case is.
class EntityType(StrEnum):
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


# The part an entity plays in the case.
class EntityRole(StrEnum):
    AFFECTED = "affected"
    ATTACKER = "attacker"
    RELATED = "related"


# Where an entity's value was read from.
class EntitySource(StrEnum):
    PAYLOAD = "payload"
    TOOL_CALL = "tool_call"


# The stored half of a tool call an entity's value sits in.
class ToolCallPart(StrEnum):
    ARGUMENTS = "arguments"
    RESULT = "result"


# A case field triage fills in from the final answer.
class CaseWriteField(StrEnum):
    DESCRIPTION = "description"
    SEVERITY = "severity"
    PRIORITY = "priority"


class CaseWriteSkipReason(StrEnum):
    """Why triage left a case field as it was."""

    PERSON_EDIT = "person_edit"
    """A person last set the field."""
    ALREADY_SET = "already_set"
    """The field had a value nobody edited by hand: the alert, a workflow
    or an API client set it."""


class TriageClass(StrEnum):
    """The agent's own two-class pick, before it is mapped to a case verdict."""

    MALICIOUS = "malicious"
    BENIGN = "benign"
