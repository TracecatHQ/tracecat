"""Contract tests proving every bundled catalog row delivers every reasoning level.

Runs every active model in ``platform_catalog.json`` at each of its declared
``reasoning_levels`` through the pinned LiteLLM Router with ``drop_params`` and
``reasoning_auto_summary`` loaded from ``litellm_config.yaml``, asserting the
provider-native reasoning parameter emitted on the wire and that no foreign
provider fields leak.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import litellm
import pytest
import yaml
from litellm.router import Router
from litellm.rust_bridge.host import http_transport as litellm_rust_http_transport

from tracecat.agent.catalog.loader import get_platform_catalog_models
from tracecat.agent.catalog.service import PlatformCatalogEntry

_VALID_LEVELS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})
_LEVEL_ORDER = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_ALL_REASONING_KEYS = frozenset(
    {
        "thinking",
        "output_config",
        "reasoning",
        "reasoning_effort",
        "generationConfig",
        "think",
        "prompt_mode",
        "additionalModelRequestFields",
    }
)
_PROVIDER_OWNED_KEYS: dict[str, frozenset[str]] = {
    "anthropic": frozenset({"thinking", "output_config"}),
    "gemini": frozenset({"generationConfig"}),
    "mistral": frozenset({"reasoning_effort"}),
    "openai": frozenset({"reasoning"}),
}
_LITELLM_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "tracecat" / "agent" / "litellm_config.yaml"
)


class _CapturedOutboundRequest(Exception):
    """Raised by the stub HTTP transport right after capturing the wire body."""


def _load_litellm_config() -> dict[str, Any]:
    config = yaml.safe_load(_LITELLM_CONFIG_PATH.read_text())
    assert isinstance(config, dict)
    return config


def _active_catalog_entries() -> list[PlatformCatalogEntry]:
    entries = get_platform_catalog_models()
    assert entries, "platform_catalog.json must contain active models"
    return entries


def _catalog_entry_id(entry: PlatformCatalogEntry) -> str:
    return f"{entry.model_provider}/{entry.model_name}"


def _reasoning_levels(entry: PlatformCatalogEntry) -> list[str]:
    levels = entry.metadata.get("reasoning_levels")
    assert isinstance(levels, list) and levels, (
        f"{_catalog_entry_id(entry)} is missing metadata.reasoning_levels"
    )
    assert all(isinstance(level, str) for level in levels)
    return levels


def _assert_no_foreign_reasoning_fields(
    body: dict[str, Any],
    *,
    provider: str,
    model_id: str,
    level: str,
) -> None:
    allowed = _PROVIDER_OWNED_KEYS[provider]
    leaked = sorted((_ALL_REASONING_KEYS - allowed) & body.keys())
    assert not leaked, (
        f"{model_id} at level {level!r} leaked foreign provider reasoning fields: {leaked}"
    )


def _assert_anthropic_payloads(
    model_id: str,
    payloads: dict[str, dict[str, Any]],
) -> None:
    budgets_by_level: list[tuple[str, int]] = []
    for level, body in payloads.items():
        _assert_no_foreign_reasoning_fields(
            body, provider="anthropic", model_id=model_id, level=level
        )
        thinking = body.get("thinking")
        output_config = body.get("output_config")

        if level == "off":
            assert thinking == {"type": "disabled"}, (
                f"{model_id} at 'off' must disable thinking, got {thinking!r}"
            )
            effort = (
                output_config.get("effort") if isinstance(output_config, dict) else None
            )
            assert effort is None, (
                f"{model_id} at 'off' must not send output_config.effort, got {effort!r}"
            )
            continue

        assert isinstance(thinking, dict), (
            f"{model_id} at {level!r} dropped thinking block; body={body!r}"
        )
        thinking_type = thinking.get("type")
        if thinking_type == "adaptive":
            assert isinstance(output_config, dict), (
                f"{model_id} at {level!r} sent adaptive thinking without output_config"
            )
            assert output_config.get("effort") == level, (
                f"{model_id} at {level!r} sent effort={output_config.get('effort')!r}"
            )
        elif thinking_type == "enabled":
            budget = thinking.get("budget_tokens")
            assert isinstance(budget, int) and budget >= 1024, (
                f"{model_id} at {level!r} sent invalid budget_tokens={budget!r}"
            )
            budgets_by_level.append((level, budget))
        else:
            pytest.fail(
                f"{model_id} at {level!r} sent unexpected thinking={thinking!r}"
            )

    if len(budgets_by_level) > 1:
        ordered = [budget for _, budget in budgets_by_level]
        assert ordered == sorted(set(ordered)), (
            f"{model_id} budget_tokens must strictly increase across levels: "
            f"{budgets_by_level}"
        )


def _assert_gemini_payloads(
    model_id: str,
    payloads: dict[str, dict[str, Any]],
) -> None:
    budgets_by_level: list[tuple[str, int]] = []
    for level, body in payloads.items():
        _assert_no_foreign_reasoning_fields(
            body, provider="gemini", model_id=model_id, level=level
        )
        generation_config = body.get("generationConfig")
        assert isinstance(generation_config, dict), (
            f"{model_id} at {level!r} emitted no generationConfig: {body!r}"
        )
        thinking_config = generation_config.get("thinkingConfig")
        assert isinstance(thinking_config, dict), (
            f"{model_id} at {level!r} emitted no thinkingConfig: {generation_config!r}"
        )

        if level == "off":
            assert thinking_config.get("thinkingBudget") == 0, (
                f"{model_id} at 'off' must set thinkingBudget=0, got {thinking_config!r}"
            )
            assert thinking_config.get("includeThoughts") is False, (
                f"{model_id} at 'off' must set includeThoughts=False, got {thinking_config!r}"
            )
            continue

        if "thinkingLevel" in thinking_config:
            assert thinking_config["thinkingLevel"] == level, (
                f"{model_id} at {level!r} degraded to "
                f"thinkingLevel={thinking_config['thinkingLevel']!r}"
            )
        elif "thinkingBudget" in thinking_config:
            budget = thinking_config["thinkingBudget"]
            assert isinstance(budget, int) and budget > 0, (
                f"{model_id} at {level!r} sent invalid thinkingBudget={budget!r}"
            )
            assert thinking_config.get("includeThoughts") is True, (
                f"{model_id} at {level!r} must enable includeThoughts, got {thinking_config!r}"
            )
            budgets_by_level.append((level, budget))
        else:
            pytest.fail(
                f"{model_id} at {level!r} emitted empty thinkingConfig={thinking_config!r}"
            )

    if len(budgets_by_level) > 1:
        ordered = [budget for _, budget in budgets_by_level]
        assert ordered == sorted(set(ordered)), (
            f"{model_id} thinkingBudget must strictly increase across levels: "
            f"{budgets_by_level}"
        )


def _assert_openai_payloads(
    model_id: str,
    payloads: dict[str, dict[str, Any]],
) -> None:
    for level, body in payloads.items():
        _assert_no_foreign_reasoning_fields(
            body, provider="openai", model_id=model_id, level=level
        )
        reasoning = body.get("reasoning")
        expected_effort = "none" if level == "off" else level
        assert isinstance(reasoning, dict), (
            f"{model_id} at {level!r} emitted no reasoning object: {body!r}"
        )
        assert reasoning.get("effort") == expected_effort, (
            f"{model_id} at {level!r} sent reasoning.effort={reasoning.get('effort')!r}, "
            f"expected {expected_effort!r}"
        )
        assert reasoning.get("summary") == "detailed", (
            f"{model_id} at {level!r} lost reasoning.summary='detailed': {reasoning!r}"
        )


def _assert_mistral_payloads(
    model_id: str,
    *,
    supports_reasoning: bool,
    payloads: dict[str, dict[str, Any]],
) -> None:
    for level, body in payloads.items():
        _assert_no_foreign_reasoning_fields(
            body, provider="mistral", model_id=model_id, level=level
        )
        if not supports_reasoning:
            assert "reasoning_effort" not in body, (
                f"Non-reasoning model {model_id} at {level!r} emitted "
                f"reasoning_effort={body['reasoning_effort']!r}"
            )
            continue

        expected_effort = "none" if level == "off" else level
        assert body.get("reasoning_effort") == expected_effort, (
            f"{model_id} at {level!r} sent reasoning_effort={body.get('reasoning_effort')!r}, "
            f"expected {expected_effort!r}"
        )


@pytest.fixture(scope="module")
def litellm_router() -> Router:
    config = _load_litellm_config()
    return Router(
        model_list=config["model_list"],
        **config["router_settings"],
        num_retries=0,
        retry_after=0,
    )


def test_platform_catalog_active_rows_declare_valid_reasoning_levels() -> None:
    entries = _active_catalog_entries()
    for entry in entries:
        model_id = _catalog_entry_id(entry)
        levels = _reasoning_levels(entry)
        assert set(levels) <= _VALID_LEVELS, f"{model_id} has unknown levels: {levels}"
        expected_order = [level for level in _LEVEL_ORDER if level in levels]
        assert levels == expected_order, (
            f"{model_id} reasoning_levels must follow canonical order: {levels}"
        )
        supports_reasoning = bool(entry.metadata.get("supports_reasoning"))
        if not supports_reasoning:
            assert levels == ["off"], (
                f"Non-reasoning model {model_id} must offer only ['off'], got {levels}"
            )
        else:
            assert any(level != "off" for level in levels), (
                f"Reasoning model {model_id} must offer at least one active level"
            )
        default_level = entry.metadata.get("default_reasoning_level")
        if default_level is not None:
            assert default_level in levels, (
                f"{model_id} default_reasoning_level={default_level!r} not in {levels}"
            )


@pytest.mark.anyio
@pytest.mark.parametrize("entry", _active_catalog_entries(), ids=_catalog_entry_id)
async def test_every_platform_catalog_row_delivers_every_reasoning_level(
    entry: PlatformCatalogEntry,
    litellm_router: Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _load_litellm_config()
    litellm_settings = config["litellm_settings"]
    assert litellm_settings["drop_params"] is True
    assert litellm_settings["reasoning_auto_summary"] is True

    monkeypatch.setattr(litellm, "drop_params", litellm_settings["drop_params"])
    monkeypatch.setattr(
        litellm,
        "reasoning_auto_summary",
        litellm_settings["reasoning_auto_summary"],
    )
    monkeypatch.setattr(
        litellm_rust_http_transport,
        "sends_through_python",
        lambda _client, _timeout=None: True,
    )

    captured_bodies: list[dict[str, Any]] = []

    async def capture_outbound_request(
        _self: httpx.AsyncClient,
        request: httpx.Request,
        *_args: Any,
        **_kwargs: Any,
    ) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        captured_bodies.append(body)
        raise _CapturedOutboundRequest()

    monkeypatch.setattr(httpx.AsyncClient, "send", capture_outbound_request)

    provider = entry.model_provider
    model_id = _catalog_entry_id(entry)
    levels = _reasoning_levels(entry)
    payloads: dict[str, dict[str, Any]] = {}

    for level in levels:
        captured_bodies.clear()
        request_kwargs: dict[str, Any] = {
            "model": model_id,
            "max_tokens": 16384,
            "messages": [{"role": "user", "content": "hi"}],
            "api_key": "test-key",
        }
        if provider == "anthropic":
            if level == "off":
                request_kwargs["thinking"] = {"type": "disabled"}
            else:
                request_kwargs["thinking"] = {"type": "adaptive"}
                request_kwargs["output_config"] = {"effort": level}
        else:
            request_kwargs["reasoning_effort"] = "none" if level == "off" else level

        try:
            await litellm_router.aanthropic_messages(**request_kwargs)
        except Exception as exc:
            if not captured_bodies:
                pytest.fail(
                    f"{model_id} at {level!r} failed before outbound send: "
                    f"{type(exc).__name__}: {exc}"
                )

        assert captured_bodies, f"{model_id} at {level!r} captured no outbound body"
        payloads[level] = captured_bodies[-1]

    if provider == "anthropic":
        _assert_anthropic_payloads(model_id, payloads)
    elif provider == "gemini":
        _assert_gemini_payloads(model_id, payloads)
    elif provider == "openai":
        _assert_openai_payloads(model_id, payloads)
    elif provider == "mistral":
        _assert_mistral_payloads(
            model_id,
            supports_reasoning=bool(entry.metadata.get("supports_reasoning")),
            payloads=payloads,
        )
    else:
        pytest.fail(f"Unhandled catalog provider {provider!r} for {model_id}")
