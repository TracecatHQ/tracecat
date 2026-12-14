"""Discovery-time provider decoders and best-effort enrichment for gateway providers.

Each provider fetcher decodes its raw payload into ``CatalogModelFacts`` once at
discovery and writes the results under standard LiteLLM-keyed catalog metadata keys.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels
from tracecat.agent.catalog.snapshot import catalog_facts_to_metadata
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

_OLLAMA_SHOW_CONCURRENCY = 8
_OLLAMA_SHOW_MAX_MODELS = 64


def _positive_int(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def _provider_root_url(base_url: str) -> str:
    stripped = base_url.rstrip("/")
    return stripped[:-3] if stripped.endswith("/v1") else stripped


def _build_gateway_auth_headers(
    *,
    api_key: str | None = None,
    api_key_header: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if api_key:
        if api_key_header and api_key_header.lower() != "authorization":
            headers[api_key_header] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    if custom_headers:
        headers.update(custom_headers)
    return headers


def decode_vllm_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode vLLM ``/v1/models`` item fields into ``CatalogModelFacts``."""
    return CatalogModelFacts(
        max_input_tokens=_positive_int(payload.get("max_model_len"))
    )


def decode_openrouter_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode OpenRouter ``/api/v1/models`` item fields into ``CatalogModelFacts``."""
    max_input = _positive_int(payload.get("context_length"))
    max_output: int | None = None
    supports_vision: bool | None = None
    supports_reasoning: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None

    top_provider = payload.get("top_provider")
    if isinstance(top_provider, Mapping):
        if max_input is None:
            max_input = _positive_int(top_provider.get("context_length"))
        max_output = _positive_int(top_provider.get("max_completion_tokens"))
    architecture = payload.get("architecture")
    if isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            supports_vision = any(
                isinstance(m, str) and (m == "image" or m.startswith("image/"))
                for m in modalities
            )
    reasoning_block = payload.get("reasoning")
    if isinstance(reasoning_block, Mapping):
        efforts = read_reasoning_levels(
            {"reasoning_levels": reasoning_block.get("supported_efforts")}
        )
        if efforts is not None:
            reasoning_levels = efforts
            supports_reasoning = any(lvl != ReasoningLevel.OFF for lvl in efforts)
    return CatalogModelFacts(
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
        reasoning_levels=reasoning_levels,
    )


def decode_litellm_facts(model_info: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode LiteLLM ``/model/info`` ``model_info`` mapping into ``CatalogModelFacts``."""
    parsed = CatalogModelFacts.from_metadata(model_info)
    if parsed.max_output_tokens is None:
        max_tokens = _positive_int(model_info.get("max_tokens"))
        if max_tokens is not None:
            return CatalogModelFacts(
                max_input_tokens=parsed.max_input_tokens,
                max_output_tokens=max_tokens,
                supports_reasoning=parsed.supports_reasoning,
                supports_vision=parsed.supports_vision,
                reasoning_levels=parsed.reasoning_levels,
                default_reasoning_level=parsed.default_reasoning_level,
            )
    return parsed


def decode_ollama_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode Ollama ``POST /api/show`` payload into ``CatalogModelFacts``."""
    max_input: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None

    ollama_info = payload.get("model_info")
    if isinstance(ollama_info, Mapping):
        for key, value in ollama_info.items():
            if isinstance(key, str) and key.endswith(".context_length"):
                if parsed := _positive_int(value):
                    max_input = parsed
                    break
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, list):
        cap_set = {c.lower() for c in capabilities if isinstance(c, str)}
        if "thinking" in cap_set:
            supports_reasoning = True
        if "vision" in cap_set:
            supports_vision = True
    return CatalogModelFacts(
        max_input_tokens=max_input,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
    )


def decode_discovered_model_metadata(
    provider: str, raw: Mapping[str, Any]
) -> dict[str, Any]:
    """Decode a discovered model row's provider-specific fields into standard catalog keys."""
    if CatalogModelFacts.from_metadata(raw) != CatalogModelFacts():
        return dict(raw)
    facts: CatalogModelFacts | None = None
    if provider == "vllm":
        facts = decode_vllm_facts(raw)
    elif provider == "openrouter":
        facts = decode_openrouter_facts(raw)
    elif provider == "litellm" and isinstance(raw.get("model_info"), Mapping):
        facts = decode_litellm_facts(raw["model_info"])
    elif provider == "ollama" and isinstance(raw.get("ollama_show"), Mapping):
        facts = decode_ollama_facts(raw["ollama_show"])
    elif "max_model_len" in raw:
        facts = decode_vllm_facts(raw)
    elif any(
        k in raw
        for k in ("context_length", "top_provider", "architecture", "reasoning")
    ):
        facts = decode_openrouter_facts(raw)
    if facts is None:
        return dict(raw)
    decoded = catalog_facts_to_metadata(facts)
    return {**decoded, **raw} if decoded else dict(raw)


async def enrich_discovered_gateway_models(
    provider: str,
    base_url: str,
    models: list[dict[str, object]],
    *,
    api_key: str | None = None,
    api_key_header: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """Best-effort fetch and decode of server-reported limits/capabilities at discovery.

    OpenRouter and vLLM return server-reported fields directly in ``/models``.
    LiteLLM exposes them on ``GET /model/info`` and Ollama exposes them per
    model on ``POST /api/show``; failures are logged once at warning level so
    discovery stays resilient while existing stored facts are preserved on upsert.
    """
    if not models:
        return models
    if provider == "litellm":
        return await _enrich_litellm_models(
            base_url=base_url,
            models=models,
            api_key=api_key,
            api_key_header=api_key_header,
            custom_headers=custom_headers,
        )
    if provider == "ollama":
        return await _enrich_ollama_models(
            base_url=base_url,
            models=models,
            api_key=api_key,
            api_key_header=api_key_header,
            custom_headers=custom_headers,
        )
    return [decode_discovered_model_metadata(provider, item) for item in models]


async def _enrich_litellm_models(
    *,
    base_url: str,
    models: list[dict[str, object]],
    api_key: str | None,
    api_key_header: str | None,
    custom_headers: dict[str, str] | None,
) -> list[dict[str, object]]:
    root_url = _provider_root_url(base_url)
    headers = _build_gateway_auth_headers(
        api_key=api_key,
        api_key_header=api_key_header,
        custom_headers=custom_headers,
    )
    try:
        async with create_outbound_http_client(
            origin_url=root_url, timeout=10.0
        ) as client:
            response = await client.get(f"{root_url}/model/info", headers=headers)
        if not response.is_success:
            logger.warning(
                "LiteLLM /model/info enrichment failed; keeping stored facts on refresh",
                status_code=response.status_code,
            )
            return models
        payload = response.json()
    except (DisallowedUrlError, httpx.HTTPError, ValueError) as exc:
        logger.warning(
            "LiteLLM /model/info enrichment failed; keeping stored facts on refresh",
            error_type=type(exc).__name__,
        )
        return models

    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return models

    decoded_by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_info = entry.get("model_info")
        if not isinstance(model_info, Mapping):
            continue
        decoded = catalog_facts_to_metadata(decode_litellm_facts(model_info))
        if not decoded:
            continue
        for key in (entry.get("model_name"), entry.get("id")):
            if isinstance(key, str) and key.strip():
                decoded_by_id.setdefault(key.strip(), decoded)

    if not decoded_by_id:
        return models

    enriched: list[dict[str, object]] = []
    for item in models:
        model_id = item.get("id")
        if (
            isinstance(model_id, str)
            and (decoded := decoded_by_id.get(model_id.strip())) is not None
        ):
            enriched.append({**decoded, **item})
        else:
            enriched.append(item)
    return enriched


async def _enrich_ollama_models(
    *,
    base_url: str,
    models: list[dict[str, object]],
    api_key: str | None,
    api_key_header: str | None,
    custom_headers: dict[str, str] | None,
) -> list[dict[str, object]]:
    root_url = _provider_root_url(base_url)
    headers = _build_gateway_auth_headers(
        api_key=api_key,
        api_key_header=api_key_header,
        custom_headers=custom_headers,
    )
    semaphore = asyncio.Semaphore(_OLLAMA_SHOW_CONCURRENCY)
    failed_count = 0

    async def _fetch_show(
        client: httpx.AsyncClient, model_id: str
    ) -> dict[str, Any] | None:
        nonlocal failed_count
        async with semaphore:
            try:
                response = await client.post(
                    f"{root_url}/api/show",
                    json={"name": model_id},
                    headers=headers,
                )
                if not response.is_success:
                    failed_count += 1
                    return None
                payload = response.json()
            except (DisallowedUrlError, httpx.HTTPError, ValueError):
                failed_count += 1
                return None
            if not isinstance(payload, Mapping):
                return None
            return catalog_facts_to_metadata(decode_ollama_facts(payload)) or None

    target_ids: list[str] = []
    for item in models[:_OLLAMA_SHOW_MAX_MODELS]:
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            target_ids.append(model_id.strip())
    if not target_ids:
        return models

    try:
        async with create_outbound_http_client(
            origin_url=root_url, timeout=5.0
        ) as client:
            results = await asyncio.gather(
                *(_fetch_show(client, model_id) for model_id in target_ids)
            )
    except (DisallowedUrlError, httpx.HTTPError, ValueError) as exc:
        logger.warning(
            "Ollama /api/show enrichment failed; keeping stored facts on refresh",
            error_type=type(exc).__name__,
        )
        return models

    if failed_count:
        logger.warning(
            "Ollama /api/show enrichment failed for some models; keeping stored facts on refresh",
            failed_count=failed_count,
            total_probed=len(target_ids),
        )

    decoded_by_id = {
        model_id: decoded
        for model_id, decoded in zip(target_ids, results, strict=True)
        if decoded is not None
    }
    if not decoded_by_id:
        return models

    enriched: list[dict[str, object]] = []
    for item in models:
        model_id = item.get("id")
        if (
            isinstance(model_id, str)
            and (decoded := decoded_by_id.get(model_id.strip())) is not None
        ):
            enriched.append({**decoded, **item})
        else:
            enriched.append(item)
    return enriched
