"""Domain types for named provider keys."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from uuid import UUID

from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.db.models import AgentCatalog, AgentProviderKey


@dataclass(frozen=True, slots=True)
class BoundKeyLookup:
    """The binding found for a run's provider: on the preset, else the workspace."""

    key: AgentProviderKey | None
    """None when nothing is bound, or the binding blocks the default credentials."""
    bound_to_preset: bool
    """True when the binding found is the preset's."""
    blocks_default_credentials: bool
    """True when the binding found has no key, blocking the default credentials."""


@dataclass(frozen=True, slots=True)
class BoundKeys:
    """The bindings for a set of presets and providers in one workspace."""

    keys: Mapping[tuple[UUID | None, str], AgentProviderKey | None]
    """Keyed by the binding's preset, None for the workspace binding, and provider.
    A None value is a binding without a key."""

    def lookup(
        self, *, preset_id: UUID | None, provider: str, skip_blocks: bool = False
    ) -> BoundKeyLookup:
        """Return the preset's binding, else the workspace's; the first found wins.

        With skip_blocks, bindings without a key are passed over.
        """
        for target in (preset_id, None):
            if (target, provider) not in self.keys:
                continue
            key = self.keys[target, provider]
            if key is None and skip_blocks:
                continue
            return BoundKeyLookup(
                key=key,
                bound_to_preset=target is not None,
                blocks_default_credentials=key is None,
            )
        return BoundKeyLookup(
            key=None, bound_to_preset=False, blocks_default_credentials=False
        )


type LoadedSource = tuple[ProviderCredentialSource, str, UUID | None, UUID | None]
"""A source, provider, catalog row and key: what one credential load reads."""


@dataclass(slots=True)
class CredentialChecks:
    """Shares reads across one preparation's credential checks.

    One query reads the bound keys for every preset and provider it covers.
    Each catalog row and credential source is read, and its runtime values
    added, once.
    """

    preset_ids: frozenset[UUID] = frozenset()
    providers: frozenset[str] = frozenset()
    bound_keys: BoundKeys | None = None
    """Bound keys for ``preset_ids`` and ``providers``; widened when a run needs more."""
    rows: dict[UUID, AgentCatalog] = field(default_factory=dict)
    loaded: dict[LoadedSource, ResolvedProviderCredentials] = field(
        default_factory=dict
    )

    @classmethod
    def covering(cls, configs: Iterable[AgentConfigPayload]) -> CredentialChecks:
        """Return checks whose bound key read covers each config's preset and provider."""
        configs = list(configs)
        return cls(
            preset_ids=frozenset(c.preset_id for c in configs if c.preset_id),
            providers=frozenset(c.model_provider for c in configs),
        )


@dataclass(frozen=True, slots=True)
class GatewayEndpoint:
    """The endpoint a gateway provider's credentials name."""

    base_url: str
    passthrough: bool
    model_name: str | None
