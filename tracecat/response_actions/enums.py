from enum import StrEnum


class ResponseActionKind(StrEnum):
    """What a response action runs."""

    WORKFLOW = "workflow"
    ACTION = "action"


class DefendTactic(StrEnum):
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
    REF_TAKEN = "response_action_ref_taken"
    REVERTS_ANOTHER = "response_action_reverts_another"
    ALREADY_REVERTED = "response_action_run_already_reverted"
