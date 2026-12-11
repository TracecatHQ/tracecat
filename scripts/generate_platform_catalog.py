"""Generate the bundled platform catalog from a pinned models.dev snapshot.

Run with `just gen-platform-catalog` (`python -m scripts.generate_platform_catalog`
from the repository root). The pinned commit and Tracecat's corrections live in
``tracecat/agent/platform_catalog_overrides.toml``. Tracecat reads the committed
JSON at runtime and never fetches models.dev.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field

from scripts.platform_catalog_matching import (
    MATCHING_DIR,
    build_matching_data,
    raise_catalog_problems,
    render_matching_data,
)
from scripts.platform_catalog_models_dev import (
    ModelFacts,
    ModelsDevModel,
    ModelsDevSnapshot,
    ReasoningLevel,
    load_models_dev,
)
from scripts.platform_catalog_pricing import (
    TextPrices,
    UnsupportedPriceError,
    resolve_text_prices,
)

# Light runtime modules only: the generator never imports the DB engine.
from tracecat.agent.catalog.bundled import parse_retired_models
from tracecat.agent.catalog.lifecycle import LIFECYCLE_METADATA_KEY
from tracecat.agent.catalog.types import (
    ModelKey,
    ModelLifecycle,
    PlatformCatalogDocument,
    RawRetiredModel,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog.json"
OVERRIDES_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog_overrides.toml"
MODELS_DEV_ARCHIVE_URL = (
    "https://github.com/anomalyco/models.dev/archive/{commit}.tar.gz"
)

# models.dev provider directory to Tracecat provider; each provider is also its own lab.
# Only their own labs' models are listed; every other provider model is matching-only.
FIRST_PARTY_PROVIDERS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "gemini",
    "mistral": "mistral",
}
# Smallest context window an agent runs in: its prompt, tools and compaction headroom.
MIN_AGENT_CONTEXT_WINDOW_TOKENS = 64_000


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, protected_namespaces=())

    reason: str = Field(min_length=1)


class _OverrideEntry(_Entry):
    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)

    @property
    def key(self) -> ModelKey:
        return ModelKey(self.model_provider, self.model_name)


class PatchEntry(_OverrideEntry):
    """A models.dev-shaped table merged into one provider model before mapping."""

    patch: dict[str, Any]


class ExcludeEntry(_OverrideEntry):
    """A model the catalog never lists, though it passes the agent model rule."""


class ExcludeFamilyEntry(_Entry):
    """A models.dev family the catalog never lists."""

    family: str = Field(min_length=1)


class ExcludeLogoEntry(_Entry):
    """A provider logo that fails validation and is not bundled."""

    provider: str = Field(min_length=1)


class UnsupportedPriceEntry(_Entry):
    """A matching row whose models.dev price is knowingly left unmapped."""

    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)


class AliasEntry(_OverrideEntry):
    """A catalog row that repeats another row's facts under a second model ID."""

    source: str = Field(min_length=1)


class LifecycleEntry(_OverrideEntry, ModelLifecycle):
    # ModelLifecycle ignores unknown keys; override entries reject them.
    model_config = _Entry.model_config

    def lifecycle(self) -> ModelLifecycle:
        return ModelLifecycle.model_validate(
            self.model_dump(include=set(ModelLifecycle.model_fields))
        )


class ModelsDevPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    # Price changes models.dev schedules by date apply from this day on.
    as_of: date


class CatalogOverrides(BaseModel):
    """Tracecat's corrections, applied on top of the models.dev snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    models_dev: ModelsDevPin
    exclude_family: tuple[ExcludeFamilyEntry, ...] = Field(default=())
    exclude: tuple[ExcludeEntry, ...] = Field(default=())
    exclude_logo: tuple[ExcludeLogoEntry, ...] = Field(default=())
    unsupported_price: tuple[UnsupportedPriceEntry, ...] = Field(default=())
    patch: tuple[PatchEntry, ...] = Field(default=())
    alias: tuple[AliasEntry, ...] = Field(default=())
    lifecycle: tuple[LifecycleEntry, ...] = Field(default=())
    retired: tuple[LifecycleEntry, ...] = Field(default=())

    @cached_property
    def retired_keys(self) -> frozenset[ModelKey]:
        return frozenset(entry.key for entry in self.retired)

    @cached_property
    def excluded_families(self) -> frozenset[str]:
        return frozenset(entry.family for entry in self.exclude_family)

    @cached_property
    def alias_sources(self) -> dict[ModelKey, ModelKey]:
        """Each alias's key and the key of the row it copies."""
        return {
            alias.key: ModelKey(alias.model_provider, alias.source)
            for alias in self.alias
        }

    @cached_property
    def excluded_logos(self) -> frozenset[str]:
        return frozenset(entry.provider for entry in self.exclude_logo)

    @cached_property
    def known_unsupported_prices(self) -> frozenset[str]:
        """Each ``provider/model`` whose price is knowingly left unmapped."""
        return frozenset(
            f"{entry.provider}/{entry.model}" for entry in self.unsupported_price
        )


@dataclass(frozen=True, slots=True)
class ProviderModel:
    """One first-class provider model under its Tracecat identity."""

    key: ModelKey
    model: ModelsDevModel


class CatalogRow(BaseModel):
    """A ``models`` row in the shape the runtime loader reads."""

    model_config = ConfigDict(frozen=True, protected_namespaces=())

    model_provider: str
    model_name: str
    metadata: dict[str, object] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PlatformCatalog:
    """The generated catalog: listed rows and retired lifecycles."""

    models: list[CatalogRow]
    retired: list[RawRetiredModel]

    def keys(self) -> set[ModelKey]:
        """Every model the catalog lists or retires."""
        return {
            ModelKey(entry.model_provider, entry.model_name)
            for entry in [*self.models, *self.retired]
        }

    def document(self) -> PlatformCatalogDocument:
        return {
            "models": [entry.model_dump(mode="json") for entry in self.models],
            "retired": [
                entry.model_dump(mode="json", exclude_none=True)
                for entry in self.retired
            ],
        }


def load_snapshot(
    models_dev_dir: Path, overrides: CatalogOverrides
) -> ModelsDevSnapshot:
    """Load a models.dev checkout once, with the overrides' patches merged in.

    Both the listed catalog and matching data read the patched rows.
    """
    directories = {
        provider: directory for directory, provider in FIRST_PARTY_PROVIDERS.items()
    }
    return load_models_dev(
        models_dev_dir,
        {
            (directories[entry.model_provider], entry.model_name): entry.patch
            for entry in overrides.patch
            if entry.model_provider in directories
        },
    )


def first_class_models(snapshot: ModelsDevSnapshot) -> list[ProviderModel]:
    """Every model a first-class provider's own lab made, under its Tracecat identity."""
    return [
        ProviderModel(key=ModelKey(model_provider, row.model_name), model=row.model)
        for directory, model_provider in FIRST_PARTY_PROVIDERS.items()
        for row in snapshot.providers[directory].models
        if row.base_model is None or row.base_model.split("/", 1)[0] == directory
    ]


def is_agent_model(model: ModelsDevModel) -> bool:
    """Whether a model has the shape an agent runs on.

    It is a chat model that reads text, answers only in text, calls tools and
    states an output cap. This leaves out live and realtime, TTS, transcription,
    embedding and image models (by type) and audio-output chat models (by output).
    """
    return (
        model.type == "chat"
        and "text" in model.modalities.input
        and model.modalities.output == ("text",)
        and model.capabilities.tools.supported
        and model.limit.output is not None
    )


def max_input_tokens(facts: ModelFacts) -> int | None:
    """The input cap, lowered so a stated input cap leaves room for a full answer.

    Only a separate input cap is lowered: models.dev gives some models an
    output cap equal to the whole context, which shares the window instead.
    """
    context, input_limit, output = (
        facts.context_window,
        facts.input_limit,
        facts.output_limit,
    )
    if input_limit is None or context is None or output is None or output >= context:
        return input_limit or context
    return min(input_limit, context - output)


def catalog_metadata(
    model_provider: str,
    facts: ModelFacts,
    prices: TextPrices | None,
    release_date: str | None,
) -> dict[str, object]:
    """A row's display name, release date, and LiteLLM-keyed facts and rates."""
    metadata: dict[str, object] = {
        "max_input_tokens": max_input_tokens(facts),
        "max_output_tokens": facts.output_limit,
        "max_tokens": facts.output_limit,
        "provider": model_provider,
        "supports_function_calling": facts.supports_tools,
        "supports_pdf_input": "application/pdf" in facts.input_modalities,
        "supports_reasoning": facts.supports_reasoning,
        "supports_response_schema": facts.supports_structured_output,
        "supports_tool_choice": facts.supports_tool_choice,
        "supports_vision": any(
            modality == "image" or modality.startswith("image/")
            for modality in facts.input_modalities
        ),
    }
    if facts.name is not None:
        metadata["display_name"] = facts.name
    if release_date is not None:
        metadata["release_date"] = release_date
    if facts.reasoning_levels is not None:
        metadata["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    if facts.default_reasoning_level is not None:
        metadata["default_reasoning_level"] = facts.default_reasoning_level.value
    if prices is not None:
        metadata |= prices.flat_rates()
    return metadata


def _with_lifecycle(
    metadata: dict[str, object], lifecycle: ModelLifecycle | None
) -> dict[str, object]:
    """``metadata`` with its lifecycle replaced when ``lifecycle`` is given."""
    if lifecycle is None:
        return metadata
    return {
        **metadata,
        LIFECYCLE_METADATA_KEY: lifecycle.model_dump(mode="json", exclude_none=True),
    }


def _row_problems(
    key: ModelKey, facts: ModelFacts, prices: TextPrices | None
) -> list[str]:
    """The checks a listed models.dev row fails; aliases copy these rows."""
    levels = facts.reasoning_levels or ()
    default = facts.default_reasoning_level
    tiers = prices.long_context_tiers if prices else {}
    checks = {
        "Rows without input and output prices": prices is None,
        # The runtime prices listed rows with LiteLLM keys, which hold no other condition.
        "Listed rows take no time-of-day or request-feature prices": prices is not None
        and prices.has_conditional_rates(),
        # LiteLLM drops a tier without an input rate and prices only one tier.
        "Long-context tiers without an input price": any(
            "input_cost_per_token" not in tier for tier in tiers.values()
        ),
        "More than one long-context tier": len(tiers) > 1,
        # The agent model rule ignores the window, so a small row fails here; exclude it.
        "Rows below the agent context window": (max_input_tokens(facts) or 0)
        < MIN_AGENT_CONTEXT_WINDOW_TOKENS,
        "Output caps above the context window": (facts.output_limit or 0)
        > (facts.context_window or facts.input_limit or 0),
        # models.dev omits Claude defaults; the overrides state the level Claude Code runs.
        "Reasoning Claude rows need a default level": key.model_provider == "anthropic"
        and bool(set(levels) - {ReasoningLevel.OFF})
        and default is None,
        "Default levels the row does not accept": default is not None
        and default not in levels,
        "Reasoning rows without a level above off": facts.supports_reasoning
        and tuple(levels) == (ReasoningLevel.OFF,),
    }
    return [problem for problem, failed in checks.items() if failed]


def _override_problems(
    overrides: CatalogOverrides,
    agent_models: list[ProviderModel],
    models_dev_rows: Mapping[ModelKey, Mapping[str, object]],
    rows: Mapping[ModelKey, Mapping[str, object]],
) -> dict[str, Set[ModelKey] | Set[str]]:
    """Override entries that name models the catalog does not have as they expect."""
    aliases = overrides.alias_sources
    # An alias copies its source's lifecycle unless it has its own.
    with_lifecycle = {entry.key for entry in overrides.lifecycle}
    with_lifecycle |= {
        alias for alias, source in aliases.items() if source in with_lifecycle
    }
    current = rows.keys() - with_lifecycle
    return {
        "Family exclusions name no model the catalog could list": overrides.excluded_families
        - {model.model.family for model in agent_models},
        "Exclusions name no model the catalog could list": {
            entry.key for entry in overrides.exclude
        }
        - {
            model.key
            for model in agent_models
            if model.model.family not in overrides.excluded_families
        },
        "Patches name models the catalog does not list from models.dev": {
            entry.key for entry in overrides.patch
        }
        - models_dev_rows.keys(),
        "Aliases name sources the catalog does not list": set(aliases.values())
        - models_dev_rows.keys(),
        "Aliases reuse a models.dev model ID": aliases.keys() & models_dev_rows.keys(),
        "Lifecycles name models the catalog does not list": {
            entry.key for entry in overrides.lifecycle
        }
        - rows.keys(),
        "Retired models are still listed": rows.keys() & overrides.retired_keys,
        "Replacements must be listed models without a lifecycle": {
            entry.key
            for entry in (*overrides.lifecycle, *overrides.retired)
            if (replacement := entry.replacement_key(entry.model_provider)) is not None
            and replacement not in current
        },
    }


def build_platform_catalog(
    snapshot: ModelsDevSnapshot, overrides: CatalogOverrides
) -> PlatformCatalog:
    """Build the listed catalog from a patched models.dev snapshot and Tracecat's overrides.

    A retired or excluded model never appears in ``models``, even while
    models.dev lists it. A model models.dev marks deprecated stays listed only
    when the overrides give it a lifecycle. An alias copies its source's row,
    lifecycle included, and its own lifecycle replaces the source's.
    """
    as_of = overrides.models_dev.as_of
    lifecycles = {entry.key: entry.lifecycle() for entry in overrides.lifecycle}
    excluded = {entry.key for entry in overrides.exclude}
    agent_models = [
        provider_model
        for provider_model in first_class_models(snapshot)
        if is_agent_model(provider_model.model)
    ]
    models_dev_rows: dict[ModelKey, dict[str, object]] = {}
    problems: defaultdict[str, set[ModelKey]] = defaultdict(set)
    for provider_model in agent_models:
        key, model = provider_model.key, provider_model.model
        if (
            key in overrides.retired_keys
            or key in excluded
            or model.family in overrides.excluded_families
            or (model.status == "deprecated" and key not in lifecycles)
        ):
            continue
        try:
            prices = resolve_text_prices(model.cost, as_of)
        except UnsupportedPriceError as error:
            problems[f"Unsupported prices ({error})"].add(key)
            continue
        facts = ModelFacts.from_model(model)
        for problem in _row_problems(key, facts, prices):
            problems[problem].add(key)
        models_dev_rows[key] = _with_lifecycle(
            catalog_metadata(key.model_provider, facts, prices, model.release_date),
            lifecycles.get(key),
        )
    rows = models_dev_rows | {
        alias: _with_lifecycle(row, lifecycles.get(alias))
        for alias, source in overrides.alias_sources.items()
        if (row := models_dev_rows.get(source)) is not None
    }
    raise_catalog_problems(
        {
            **problems,
            **_override_problems(overrides, agent_models, models_dev_rows, rows),
        }
    )
    return PlatformCatalog(
        models=[
            CatalogRow(
                model_provider=key.model_provider,
                model_name=key.model_name,
                metadata=dict(sorted(metadata.items())),
            )
            for key, metadata in sorted(rows.items())
        ],
        retired=[
            RawRetiredModel(
                model_provider=entry.model_provider,
                model_name=entry.model_name,
                lifecycle=entry.lifecycle(),
            )
            for entry in sorted(overrides.retired, key=lambda entry: entry.key)
        ],
    )


def render_catalog(catalog: PlatformCatalog) -> dict[Path, bytes]:
    return {
        CATALOG_PATH: orjson.dumps(catalog.document(), option=orjson.OPT_INDENT_2)
        + b"\n"
    }


def load_overrides(path: Path = OVERRIDES_PATH) -> CatalogOverrides:
    return CatalogOverrides.model_validate(
        tomllib.loads(path.read_text(encoding="utf-8"))
    )


def unlisted_models(previous: bytes, catalog: PlatformCatalog) -> list[ModelKey]:
    """Models the previous catalog listed or retired that the new one drops."""
    document = orjson.loads(previous)
    previous_rows = [CatalogRow.model_validate(entry) for entry in document["models"]]
    previous_keys = {
        ModelKey(row.model_provider, row.model_name) for row in previous_rows
    } | parse_retired_models(document).keys()
    return sorted(previous_keys - catalog.keys())


def download_models_dev(commit: str, destination: Path) -> Path:
    """Extract the provider and lab files of one models.dev commit."""
    response = httpx.get(
        MODELS_DEV_ARCHIVE_URL.format(commit=commit), follow_redirects=True, timeout=120
    ).raise_for_status()
    wanted = ("models/", "providers/")
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        members = [
            member
            for member in archive.getmembers()
            if member.name.partition("/")[2].startswith(wanted)
        ]
        archive.extractall(destination, members=members, filter="data")
    [root] = destination.iterdir()
    return root


def verify_checkout_commit(models_dev_dir: Path, commit: str) -> None:
    """Fail unless a git checkout of models.dev is at the pinned commit."""
    if not (models_dev_dir / ".git").exists():
        raise SystemExit(
            f"{models_dev_dir} is not a git checkout; clone models.dev at {commit}"
        )

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(models_dev_dir), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    if (head := git("rev-parse", "HEAD")) != commit:
        raise SystemExit(
            f"{models_dev_dir} is at {head}; check out the pinned commit {commit}"
        )
    if git("status", "--porcelain"):
        raise SystemExit(
            f"{models_dev_dir} has local changes; the catalog reads {commit}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models-dev",
        type=Path,
        help="Read a local models.dev checkout at the pinned commit instead of downloading it",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if regenerating would change the committed catalog",
    )
    args = parser.parse_args()
    overrides = load_overrides()
    previous = CATALOG_PATH.read_bytes() if CATALOG_PATH.exists() else None
    if args.models_dev is not None:
        verify_checkout_commit(args.models_dev, overrides.models_dev.commit)
    with tempfile.TemporaryDirectory() as download_dir:
        snapshot = load_snapshot(
            args.models_dev
            or download_models_dev(overrides.models_dev.commit, Path(download_dir)),
            overrides,
        )
    catalog = build_platform_catalog(snapshot, overrides)
    matching = build_matching_data(
        snapshot,
        overrides.excluded_logos,
        overrides.known_unsupported_prices,
        overrides.models_dev.as_of,
    )
    if unsupported := {
        row: reason
        for row, reason in matching.unsupported_price_rows().items()
        if row not in overrides.known_unsupported_prices
    }:
        print(
            f"Warning: {len(unsupported)} matching rows have prices the generator"
            f" cannot read, stored as null: {unsupported}",
            file=sys.stderr,
        )
    rendered = render_catalog(catalog) | render_matching_data(matching)
    stale_files = {
        path for pattern in ("*.json", "*.svg") for path in MATCHING_DIR.rglob(pattern)
    } - rendered.keys()
    if args.check:
        for path in sorted(stale_files | rendered.keys()):
            if (
                path in stale_files
                or not path.exists()
                or path.read_bytes() != rendered[path]
            ):
                raise SystemExit(f"{path} is stale; run `just gen-platform-catalog`")
        print("Platform catalog is up to date")
        return
    if previous is not None and (dropped := unlisted_models(previous, catalog)):
        raise SystemExit(
            f"Retire or alias these models in {OVERRIDES_PATH.name} first: {dropped}"
        )
    for path in stale_files:
        path.unlink()
    for path, content in rendered.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    matching_bytes = sum(
        len(content) for path, content in rendered.items() if path != CATALOG_PATH
    )
    print(
        f"Wrote {len(catalog.models)} models and {len(catalog.retired)} retired from"
        f" models.dev {overrides.models_dev.commit}, plus matching data for"
        f" {len(matching.base_models)} base models and"
        f" {sum(len(provider.rows) for provider in matching.providers.values())}"
        f" rows of {len(matching.providers)} providers ({matching_bytes:,} bytes)"
    )


if __name__ == "__main__":
    main()
