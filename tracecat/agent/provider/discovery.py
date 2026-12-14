"""Best-effort HTTP enrichment for built-in gateway discovery (LiteLLM, Ollama).

Pure payload decoders live in ``tracecat.agent.catalog.server_facts`` so the
catalog package never imports from ``tracecat.agent.provider``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from tracecat.agent.catalog.server_facts import (
    decode_litellm_facts,
    decode_ollama_facts,
)
from tracecat.agent.catalog.snapshot import catalog_facts_to_metadata
from tracecat.agent.provider.service import build_gateway_auth_headers
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

_OLLAMA_SHOW_CONCURRENCY = 8
_OLLAMA_SHOW_MAX_MODELS = 64


@dataclass(frozen=True, slots=True)
class GatewayEnrichmentResult:
    """Enriched gateway model payloads plus IDs whose enrichment failed or was skipped."""

    models: list[dict[str, object]]
    failed_model_ids: frozenset[str] = frozenset()


def _provider_root_url(base_url: str) -> str:
    stripped = base_url.rstrip("/")
    return stripped[:-3] if stripped.lower().endswith("/v1") else stripped


def _all_model_ids(models: list[dict[str, object]]) -> frozenset[str]:
    ids: set[str] = set()
    for item in models:
        model_id = item.get("id") or item.get("model_name")
        if isinstance(model_id, str) and model_id.strip():
            ids.add(model_id.strip())
    return frozenset(ids)


async def enrich_discovered_gateway_models(
    provider: str,
    base_url: str,
    models: list[dict[str, object]],
    *,
    api_key: str | None = None,
    api_key_header: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> GatewayEnrichmentResult:
    """Best-effort fetch of secondary gateway endpoints (LiteLLM ``/model/info``, Ollama ``/api/show``).

    OpenRouter and vLLM return server-reported fields directly in ``/models``,
    which ``upsert_discovered_models`` decodes once. Failed or capped secondary
    fetches are recorded in ``failed_model_ids`` so upsert preserves prior facts
    only for those models while successful refreshes replace stale facts.
    """
    if not models:
        return GatewayEnrichmentResult(models=models)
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
    return GatewayEnrichmentResult(models=models)


async def _enrich_litellm_models(
    *,
    base_url: str,
    models: list[dict[str, object]],
    api_key: str | None,
    api_key_header: str | None,
    custom_headers: dict[str, str] | None,
) -> GatewayEnrichmentResult:
    root_url = _provider_root_url(base_url)
    headers = build_gateway_auth_headers(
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
            return GatewayEnrichmentResult(
                models=models, failed_model_ids=_all_model_ids(models)
            )
        payload = response.json()
    except (DisallowedUrlError, httpx.HTTPError, ValueError) as exc:
        logger.warning(
            "LiteLLM /model/info enrichment failed; keeping stored facts on refresh",
            error_type=type(exc).__name__,
        )
        return GatewayEnrichmentResult(
            models=models, failed_model_ids=_all_model_ids(models)
        )

    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return GatewayEnrichmentResult(
            models=models, failed_model_ids=_all_model_ids(models)
        )

    decoded_by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_info = entry.get("model_info")
        if not isinstance(model_info, Mapping):
            continue
        decoded = catalog_facts_to_metadata(decode_litellm_facts(model_info))
        for key in (entry.get("model_name"), entry.get("id")):
            if isinstance(key, str) and key.strip():
                decoded_by_id.setdefault(key.strip(), decoded)

    enriched: list[dict[str, object]] = []
    for item in models:
        model_id = item.get("id")
        if (
            isinstance(model_id, str)
            and (decoded := decoded_by_id.get(model_id.strip())) is not None
        ):
            enriched.append({**item, **decoded})
        else:
            enriched.append(item)
    return GatewayEnrichmentResult(models=enriched)


async def _enrich_ollama_models(
    *,
    base_url: str,
    models: list[dict[str, object]],
    api_key: str | None,
    api_key_header: str | None,
    custom_headers: dict[str, str] | None,
) -> GatewayEnrichmentResult:
    root_url = _provider_root_url(base_url)
    headers = build_gateway_auth_headers(
        api_key=api_key,
        api_key_header=api_key_header,
        custom_headers=custom_headers,
    )
    semaphore = asyncio.Semaphore(_OLLAMA_SHOW_CONCURRENCY)
    failed_ids: set[str] = set()

    async def _fetch_show(
        client: httpx.AsyncClient, model_id: str
    ) -> dict[str, Any] | None:
        async with semaphore:
            try:
                response = await client.post(
                    f"{root_url}/api/show",
                    json={"name": model_id},
                    headers=headers,
                )
                if not response.is_success:
                    failed_ids.add(model_id)
                    return None
                payload = response.json()
            except (DisallowedUrlError, httpx.HTTPError, ValueError):
                failed_ids.add(model_id)
                return None
            if not isinstance(payload, Mapping):
                failed_ids.add(model_id)
                return None
            return catalog_facts_to_metadata(decode_ollama_facts(payload))

    target_ids: list[str] = []
    for item in models[:_OLLAMA_SHOW_MAX_MODELS]:
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            target_ids.append(model_id.strip())
    # Models beyond the probe cap were not enriched; keep their stored facts.
    for item in models[_OLLAMA_SHOW_MAX_MODELS:]:
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            failed_ids.add(model_id.strip())

    if not target_ids:
        return GatewayEnrichmentResult(
            models=models, failed_model_ids=frozenset(failed_ids)
        )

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
        return GatewayEnrichmentResult(
            models=models, failed_model_ids=_all_model_ids(models)
        )

    probed_failures = failed_ids & set(target_ids)
    if probed_failures:
        logger.warning(
            "Ollama /api/show enrichment failed for some models; keeping stored facts on refresh",
            failed_count=len(probed_failures),
            total_probed=len(target_ids),
        )

    decoded_by_id = {
        model_id: decoded
        for model_id, decoded in zip(target_ids, results, strict=True)
        if decoded is not None
    }

    enriched: list[dict[str, object]] = []
    for item in models:
        model_id = item.get("id")
        if (
            isinstance(model_id, str)
            and (decoded := decoded_by_id.get(model_id.strip())) is not None
        ):
            enriched.append({**item, **decoded})
        else:
            enriched.append(item)
    return GatewayEnrichmentResult(
        models=enriched, failed_model_ids=frozenset(failed_ids)
    )
