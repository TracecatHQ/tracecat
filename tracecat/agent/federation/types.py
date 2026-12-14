"""Domain value types and shared single-flight helper for provider federation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any


class KeyedSingleFlight[K, V]:
    """Coalesce concurrent async calls for the same key into one shared task."""

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Task[V]] = {}

    def _release(self, key: K, task: asyncio.Task[V]) -> None:
        if self._inflight.get(key) is task:
            self._inflight.pop(key, None)
        if not task.cancelled():
            # Consume unhandled exceptions if all shielded callers cancelled.
            task.exception()

    async def run(self, key: K, factory: Callable[[], Coroutine[Any, Any, V]]) -> V:
        """Run ``factory()`` once per key across concurrent callers."""
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(factory())
            self._inflight[key] = task
            task.add_done_callback(lambda done, k=key: self._release(k, done))
        return await asyncio.shield(task)

    def clear(self) -> None:
        """Drop tracked in-flight tasks (tests)."""
        self._inflight.clear()


@dataclass(frozen=True, slots=True)
class OpenAIFederation:
    identity_provider_id: str
    service_account_id: str


@dataclass(frozen=True, slots=True)
class AnthropicFederation:
    organization_id: str
    federation_rule_id: str
    service_account_id: str
    workspace_id: str | None


@dataclass(frozen=True, slots=True)
class AzureFederation:
    tenant_id: str
    client_id: str


type FederationSettings = OpenAIFederation | AnthropicFederation | AzureFederation


@dataclass(frozen=True, slots=True)
class ExchangedToken:
    """Short-lived provider access token and its reported lifetime in seconds."""

    token: str = field(repr=False)
    expires_in: int | None = None
