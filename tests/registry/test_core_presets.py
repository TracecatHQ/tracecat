from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from tracecat_registry.context import RegistryContext, clear_context, set_context
from tracecat_registry.core.presets import update_preset


@pytest.fixture
async def preset_registry_context() -> AsyncIterator[MagicMock]:
    ctx = MagicMock()
    ctx.agents.update_preset = AsyncMock(return_value={"slug": "triage"})
    set_context(cast(RegistryContext, ctx))
    try:
        yield ctx
    finally:
        clear_context()


@pytest.mark.anyio
async def test_update_preset_clears_reasoning_effort(
    preset_registry_context: MagicMock,
) -> None:
    await update_preset("triage", clear_reasoning_effort=True)

    # An explicit null runs the model's default level.
    preset_registry_context.agents.update_preset.assert_awaited_once_with(
        "triage", reasoning_effort=None
    )


@pytest.mark.anyio
async def test_update_preset_leaves_reasoning_effort_unchanged_by_default(
    preset_registry_context: MagicMock,
) -> None:
    await update_preset("triage", name="Triage")

    preset_registry_context.agents.update_preset.assert_awaited_once_with(
        "triage", name="Triage"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "level"),
    [
        ("reasoning_effort", {"reasoning_effort": "high"}),
        ("enable_thinking", {"enable_thinking": True}),
    ],
)
async def test_update_preset_rejects_a_level_with_clear(
    preset_registry_context: MagicMock, field: str, level: dict[str, Any]
) -> None:
    with pytest.raises(
        ValueError, match=f"Pass either {field} or clear_reasoning_effort, not both"
    ):
        await update_preset("triage", clear_reasoning_effort=True, **level)

    preset_registry_context.agents.update_preset.assert_not_awaited()
