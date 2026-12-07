"""Types for registry version locks."""

import asyncio
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator


class RegistryLock(BaseModel):
    """Registry version lock with action-level bindings for O(1) resolution.

    Attributes:
        origins: Maps repository origin to pinned version string.
            Example: {"tracecat_registry": "2024.12.10.123456"}
        actions: Maps action name to its source origin.
            Example: {"core.transform.reshape": "tracecat_registry"}
        origin_fingerprints: Optional immutable manifest fingerprints for origins.
            New executors use the builtin fingerprint to decide whether their
            bundled tracecat_registry package is an exact match for the lock.
    """

    origins: dict[str, str]
    actions: dict[str, str]
    origin_fingerprints: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_action_origins(self) -> Self:
        """Ensure all action origins reference valid origin keys."""
        # Get valid origin keys and referenced origins from actions
        valid_origins = set(self.origins.keys())
        referenced_origins = set(self.actions.values())

        # Check for orphaned references (actions pointing to non-existent origins)
        orphaned = referenced_origins - valid_origins
        if orphaned:
            raise ValueError(
                f"Actions reference unknown origins: {sorted(orphaned)}. "
                f"Valid origins are: {sorted(valid_origins)}"
            )

        unknown_fingerprint_origins = set(self.origin_fingerprints) - valid_origins
        if unknown_fingerprint_origins:
            raise ValueError(
                "Origin fingerprints reference unknown origins: "
                f"{sorted(unknown_fingerprint_origins)}. "
                f"Valid origins are: {sorted(valid_origins)}"
            )

        return self


@dataclass(frozen=True, slots=True)
class TemplateStep:
    ref: str
    action: str


@dataclass(frozen=True, slots=True)
class LockIndex:
    """What lock resolution needs from one immutable registry version.

    A parsed platform manifest takes ~60 MB, so the cache keeps this compact
    index instead of the manifest.
    """

    fingerprint: str | None
    """None when the manifest can't be fingerprinted; see fingerprint_error."""
    fingerprint_error: str | None
    """Why fingerprinting failed, e.g. an integer default beyond 64 bits.

    Only versions the lock considers (platform, plus org when the custom
    registry entitlement is on) are fingerprinted, as before. The error is
    raised there, so an excluded org registry can't break resolution.
    """
    action_names: frozenset[str]
    template_steps: Mapping[str, tuple[TemplateStep, ...]]
    invalid_implementations: Mapping[str, dict[str, Any]]
    """Raw implementations that fail validation, keyed by action name.

    Kept as the manifest stores them (an untyped dict) so resolving one of
    these actions raises the original validation error, while actions nobody
    uses don't break lock resolution for the whole registry.
    """

    def require_fingerprint(self) -> str:
        """Return the fingerprint, or raise the error that prevented it."""
        if self.fingerprint is None:
            raise TypeError(self.fingerprint_error)
        return self.fingerprint


@dataclass(frozen=True, slots=True)
class LockRow:
    origin: str
    version: str
    index: LockIndex


@dataclass(slots=True)
class KeyLock:
    lock: asyncio.Lock
    # Holders and waiters, plus one for a running build.
    users: int = 0
    build: asyncio.Task[LockIndex] | None = None


type KeyLockKey = tuple[asyncio.AbstractEventLoop, Hashable]
