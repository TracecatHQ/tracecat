"""The models.dev snapshot: its schema, the model facts the catalog keeps, and loading."""

from __future__ import annotations

import copy
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field

# Raw TOML tables: models.dev merges files before its schema applies, and so does this.
type TomlTable = dict[str, Any]
# A provider model by its models.dev provider directory and model ID.
type ProviderModelId = tuple[str, str]


class ReasoningLevel(StrEnum):
    """Reasoning effort a model accepts; member order (none to most) ranks levels."""

    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class _ModelsDevFields(BaseModel):
    """The models.dev fields the catalog reads; the rest are ignored."""

    model_config = ConfigDict(extra="ignore", frozen=True)


class ToolSupport(_ModelsDevFields):
    supported: bool
    choice: tuple[str, ...] = Field(default=())


class ReasoningDefault(_ModelsDevFields):
    type: Literal["toggle", "effort", "budget"]
    value: bool | str | float


class ReasoningSupport(_ModelsDevFields):
    supported: bool
    toggle: bool = Field(default=False)
    effort: tuple[str, ...] = Field(default=())
    # Only its presence matters: a budget maps to low, medium and high.
    budget: dict[str, object] | None = Field(default=None)
    default: ReasoningDefault | None = Field(default=None)


class Capabilities(_ModelsDevFields):
    tools: ToolSupport
    reasoning: ReasoningSupport
    structured_output: bool = Field(default=False)


class Modalities(_ModelsDevFields):
    input: tuple[str, ...]
    output: tuple[str, ...]


class Limit(_ModelsDevFields):
    context: int | None = Field(default=None)
    input: int | None = Field(default=None)
    output: int | None = Field(default=None)


class CachePrices(_ModelsDevFields):
    read: float | None = Field(default=None)
    write: float | dict[str, float] | None = Field(default=None)


class InputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = Field(default=None)
    cache: CachePrices | None = Field(default=None)


class InputCost(_ModelsDevFields):
    # Prices are per million of this unit.
    unit: str = Field(default="token")
    price: float
    cache: CachePrices | None = Field(default=None)
    overrides: tuple[InputPriceOverride, ...] = Field(default=())


class OutputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = Field(default=None)
    reasoning: float | None = Field(default=None)


class OutputCost(_ModelsDevFields):
    unit: str = Field(default="token")
    price: float
    # Reasoning tokens bill at the output price when unset.
    reasoning: float | None = Field(default=None)
    overrides: tuple[OutputPriceOverride, ...] = Field(default=())


class TextCost(_ModelsDevFields):
    input: InputCost | None = Field(default=None)
    output: OutputCost | None = Field(default=None)


class CostMultiplier(_ModelsDevFields):
    when: dict[str, object]
    # A number scales every price; a table scales the prices it names.
    factor: float | dict[str, Any]


class Cost(_ModelsDevFields):
    text: TextCost | None = Field(default=None)
    multipliers: tuple[CostMultiplier, ...] = Field(default=())

    def text_prices(self) -> tuple[InputCost, OutputCost] | None:
        """The text input and output costs, when both are stated."""
        text = self.text
        if text is None or text.input is None or text.output is None:
            return None
        return text.input, text.output


class ModelsDevModel(_ModelsDevFields):
    """A provider model after the models.dev ``base_model`` merge."""

    name: str | None = Field(default=None)
    # YYYY-MM-DD, or YYYY-MM when models.dev knows only the month.
    release_date: str | None = Field(
        default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?$"
    )
    type: str = Field(default="chat")
    family: str | None = Field(default=None)
    status: Literal["alpha", "beta", "deprecated"] | None = Field(default=None)
    modalities: Modalities
    capabilities: Capabilities
    limit: Limit = Field(default=Limit())
    cost: Cost | None = Field(default=None)
    # Read only for tool choice modes, which an API can add.
    api: dict[str, object] = Field(default_factory=dict)

    def supports_tool_choice(self) -> bool:
        """Whether the model or any of its APIs states tool choice modes."""
        if self.capabilities.tools.choice:
            return True
        for entry in self.api.values():
            match entry:
                case {"capabilities": {"tools": {"choice": [_, *_]}}}:
                    return True
        return False


class ModelsDevProvider(_ModelsDevFields):
    """A models.dev ``provider.toml``."""

    name: str
    # Base URL of the provider's default API; unset when its SDK supplies one.
    api: str | None = Field(default=None)


def _effort_level(effort: str) -> ReasoningLevel:
    return ReasoningLevel.OFF if effort == "none" else ReasoningLevel(effort)


def reasoning_levels(reasoning: ReasoningSupport) -> list[ReasoningLevel] | None:
    """Map models.dev reasoning controls to levels, or None when always on.

    Effort lists map as-is with ``none`` as off; without one, a budget gives low
    to high and a toggle alone gives high. A toggle adds off. A model without
    reasoning accepts only off.
    """
    if not reasoning.supported:
        return [ReasoningLevel.OFF]
    # "default" names the provider's default, not a level.
    if efforts := [effort for effort in reasoning.effort if effort != "default"]:
        levels = {_effort_level(effort) for effort in efforts}
    elif reasoning.budget is not None:
        levels = {ReasoningLevel.LOW, ReasoningLevel.MEDIUM, ReasoningLevel.HIGH}
    elif reasoning.toggle:
        levels = {ReasoningLevel.HIGH}
    else:
        return None
    if reasoning.toggle:
        levels.add(ReasoningLevel.OFF)
    return [level for level in ReasoningLevel if level in levels]


def default_reasoning_level(reasoning: ReasoningSupport) -> ReasoningLevel | None:
    if not reasoning.supported:
        return None
    match reasoning.default:
        case ReasoningDefault(type="effort", value=str(effort)) if effort != "default":
            return _effort_level(effort)
        case _:
            return None


class ModelFacts(BaseModel):
    """What the catalog keeps about a model; every field is present, null when unstated."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None
    # models.dev's model type, such as chat, embedding or image.
    type: str
    context_window: int | None
    input_limit: int | None
    output_limit: int | None
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    supports_tools: bool
    supports_tool_choice: bool
    supports_structured_output: bool
    supports_reasoning: bool
    reasoning_levels: tuple[ReasoningLevel, ...] | None
    default_reasoning_level: ReasoningLevel | None

    @classmethod
    def from_model(cls, model: ModelsDevModel) -> Self:
        reasoning = model.capabilities.reasoning
        levels = reasoning_levels(reasoning)
        return cls(
            name=model.name,
            type=model.type,
            context_window=model.limit.context,
            input_limit=model.limit.input,
            output_limit=model.limit.output,
            input_modalities=model.modalities.input,
            output_modalities=model.modalities.output,
            supports_tools=model.capabilities.tools.supported,
            supports_tool_choice=model.supports_tool_choice(),
            supports_structured_output=model.capabilities.structured_output,
            supports_reasoning=reasoning.supported,
            reasoning_levels=None if levels is None else tuple(levels),
            default_reasoning_level=default_reasoning_level(reasoning),
        )


@dataclass(frozen=True, slots=True)
class ProviderModelRow:
    """One provider model file, merged onto its base model as models.dev merges it."""

    model_name: str
    base_model: str | None
    model: ModelsDevModel


@dataclass(frozen=True, slots=True)
class ModelsDevProviderDirectory:
    """One models.dev provider directory: its ``provider.toml``, models and logo."""

    provider: ModelsDevProvider
    models: tuple[ProviderModelRow, ...]
    logo: bytes | None


@dataclass(frozen=True, slots=True)
class ModelsDevSnapshot:
    """Every lab base model and provider directory of one models.dev commit."""

    base_models: dict[str, ModelsDevModel]
    providers: dict[str, ModelsDevProviderDirectory]


def _read_toml(path: Path) -> TomlTable:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def merge_tables(base: TomlTable, override: Mapping[str, Any]) -> TomlTable:
    """Merge as models.dev does: tables merge key by key; arrays and values replace."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = merge_tables(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _omit(table: TomlTable, dotted_paths: Iterable[str]) -> None:
    """Drop ``base_model_omit`` paths, pruning tables they leave empty."""
    for dotted_path in dotted_paths:
        *parents, leaf = dotted_path.split(".")
        trail: list[tuple[TomlTable, str]] = []
        current = table
        for part in parents:
            child = current.get(part)
            if not isinstance(child, dict):
                break
            trail.append((current, part))
            current = child
        else:
            current.pop(leaf, None)
            for parent, part in reversed(trail):
                if parent[part]:
                    break
                del parent[part]


def _provider_model(
    provider: str,
    path: Path,
    models_dir: Path,
    lab_tables: Mapping[str, TomlTable],
    patches: Mapping[ProviderModelId, Mapping[str, Any]],
) -> ProviderModelRow:
    model_name = path.relative_to(models_dir).with_suffix("").as_posix()
    table = _read_toml(path)
    base_model = table.pop("base_model", None)
    omit = table.pop("base_model_omit", [])
    if base_model is not None:
        if (lab_table := lab_tables.get(base_model)) is None:
            raise ValueError(f"{path} names unknown base model {base_model!r}")
        table = merge_tables(lab_table, table)
        _omit(table, omit)
    if (patch := patches.get((provider, model_name))) is not None:
        table = merge_tables(table, patch)
    return ProviderModelRow(
        model_name=model_name,
        base_model=base_model,
        model=ModelsDevModel.model_validate(table),
    )


def load_models_dev(
    models_dev_dir: Path, patches: Mapping[ProviderModelId, Mapping[str, Any]]
) -> ModelsDevSnapshot:
    """Read every lab and provider file once, with ``patches`` merged into their rows."""
    labs_dir = models_dev_dir / "models"
    lab_tables = {
        path.relative_to(labs_dir).with_suffix("").as_posix(): _read_toml(path)
        for path in sorted(labs_dir.rglob("*.toml"))
    }
    providers: dict[str, ModelsDevProviderDirectory] = {}
    for provider_dir in sorted((models_dev_dir / "providers").iterdir()):
        if not provider_dir.is_dir():
            continue
        models_dir = provider_dir / "models"
        models = tuple(
            _provider_model(provider_dir.name, path, models_dir, lab_tables, patches)
            for path in sorted(models_dir.rglob("*.toml"))
        )
        logo_path = provider_dir / "logo.svg"
        providers[provider_dir.name] = ModelsDevProviderDirectory(
            provider=ModelsDevProvider.model_validate(
                _read_toml(provider_dir / "provider.toml")
            ),
            models=models,
            logo=logo_path.read_bytes() if logo_path.exists() else None,
        )
    return ModelsDevSnapshot(
        base_models={
            base_model: ModelsDevModel.model_validate(table)
            for base_model, table in lab_tables.items()
        },
        providers=providers,
    )
