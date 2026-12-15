import dataclasses
import json
from enum import StrEnum
from typing import TypedDict

from tracecat.exceptions import (
    TracecatConflictError,
    TracecatException,
    TracecatValidationError,
)


class ConversationNotFoundError(RuntimeError):
    """Error raised when the agent run fails because of a conversation not found in memory."""

    def __init__(self, deps: object):
        self.deps = deps
        super().__init__(f"Conversation not found in memory: {deps}")


class AgentRunError(RuntimeError):
    """Error raised when the agent run fails."""

    def __init__(
        self,
        exc_cls: type[Exception],
        exc_msg: str,
        message_history: list[dict] | None = None,
        deps: object | None = None,
    ):
        self.exc_cls = exc_cls
        self.exc_msg = exc_msg
        self.message_history = message_history
        self.deps = deps

        # Build comprehensive error message with debug info
        msg_parts = [f"Agent run failed with unhandled error: {exc_cls.__name__}"]

        if exc_msg:
            msg_parts.extend(
                [
                    "",
                    "Error details:",
                    f"  Type: {exc_cls.__name__}",
                    f"  Message: {exc_msg}",
                ]
            )

        if deps is not None:
            deps_info = [
                "",
                "Dependencies info:",
                f"  Type: {type(deps).__name__}",
            ]

            # Show dataclass fields if it's a dataclass
            if dataclasses.is_dataclass(deps):
                fields = dataclasses.fields(deps)
                field_values = []
                for field in fields:
                    try:
                        value = getattr(deps, field.name)
                        field_values.append(f"{field.name}={repr(value)}")
                    except AttributeError:
                        field_values.append(f"{field.name}=<missing>")
                deps_info.append(f"  Fields: {', '.join(field_values)}")

            msg_parts.extend(deps_info)

        if message_history:
            msg_parts.extend(
                ["", "Agent message history:", json.dumps(message_history, indent=2)]
            )

        super().__init__("\n".join(msg_parts))


class ProviderKeyCheckErrorCode(StrEnum):
    INVALID_KEY = "provider_key_invalid"
    ACCESS_DENIED = "provider_key_access_denied"
    UNREACHABLE = "provider_unreachable"
    FEDERATION_INVALID = "provider_federation_invalid"


class ProviderKeyCheckErrorDetail(TypedDict):
    code: ProviderKeyCheckErrorCode
    message: str
    field: str


class ProviderKeyCheckError(TracecatValidationError):
    """A provider rejected an API key or could not be reached to check it."""

    def __init__(
        self,
        message: str,
        *,
        code: ProviderKeyCheckErrorCode,
        field: str,
    ) -> None:
        detail: ProviderKeyCheckErrorDetail = {
            "code": code,
            "message": message,
            "field": field,
        }
        super().__init__(message, detail=detail)
        self.detail: ProviderKeyCheckErrorDetail = detail


class ProviderTokenExchangeError(Exception):
    """A provider refused, or could not complete, a workload identity exchange."""

    def __init__(self, provider: str, reason: str, *, retryable: bool) -> None:
        super().__init__(f"{provider} workload identity exchange failed: {reason}")
        self.provider = provider
        self.reason = reason
        self.retryable = retryable


class FederatedCredentialRouteError(Exception):
    """The gateway could not get federated credentials from the Tracecat API."""


class FederationSigningKeyError(RuntimeError):
    """The persisted workload identity signing key could not be decrypted or loaded."""


class ProviderFederationSettingsError(ValueError):
    """Workload identity settings are incomplete or conflict with a static key."""

    def __init__(self, message: str, *, field: str) -> None:
        super().__init__(message)
        self.field = field


class ProviderKeyNameTakenError(TracecatConflictError):
    """The organization already has a key with this name for the provider."""


class ProviderKeyAlreadyBoundError(TracecatConflictError):
    """The preset or workspace already has a key bound for the provider."""


class ProviderKeyAuthMethodMismatchError(TracecatException):
    """A key's stored values use a different auth method than its column."""
