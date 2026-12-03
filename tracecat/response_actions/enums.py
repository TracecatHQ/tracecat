from enum import StrEnum


class ResponseActionKind(StrEnum):
    """What a response action runs."""

    WORKFLOW = "workflow"
    ACTION = "action"


class D3FENDTactic(StrEnum):
    """MITRE D3FEND tactics. Every technique belongs to exactly one."""

    MODEL = "Model"
    HARDEN = "Harden"
    DETECT = "Detect"
    ISOLATE = "Isolate"
    DECEIVE = "Deceive"
    EVICT = "Evict"
    RESTORE = "Restore"


class ResponseActionSortBy(StrEnum):
    NAME = "name"
    CREATED_AT = "created_at"
    UPDATED_AT = "updated_at"


class ResponseActionErrorCode(StrEnum):
    NOT_A_RESPONSE_ACTION = "not_a_response_action"
    ALREADY_EXISTS = "response_action_already_exists"
    IN_USE = "response_action_in_use"
