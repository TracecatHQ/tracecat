"""Best-effort save-time resolution of customer-specific cloud model IDs.

Bedrock application inference profile ARNs and custom-named Azure OpenAI
deployments do not name their underlying model. When the organization has
credentials configured, these helpers resolve them once at catalog save time
so matching can inherit limits, reasoning levels, and cloud pricing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.bedrock import (
    BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
    BedrockError,
    create_bedrock_client,
    resolve_profile_foundation_model_id,
)
from tracecat.agent.catalog.cloud_matching import (
    AZURE_MODEL_ID_METADATA_KEY,
    needs_bedrock_profile_resolution,
)
from tracecat.agent.gateway_credentials import get_org_provider_credentials
from tracecat.auth.types import Role
from tracecat.db.models import Workspace
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

_AZURE_PROBE_TIMEOUT_SECONDS = 10.0
_BEDROCK_ROLE_WORKSPACE_LIMIT = 5


async def _bedrock_role_external_ids(session: AsyncSession, role: Role) -> list[str]:
    workspace_ids: list[Any] = []
    if role.workspace_id is not None:
        workspace_ids.append(role.workspace_id)
    if role.organization_id is not None:
        result = await session.execute(
            select(Workspace.id)
            .where(Workspace.organization_id == role.organization_id)
            .order_by(Workspace.created_at)
            .limit(_BEDROCK_ROLE_WORKSPACE_LIMIT)
        )
        workspace_ids.extend(
            ws_id for ws_id in result.scalars().all() if ws_id not in workspace_ids
        )
    return [build_workspace_external_id(ws_id) for ws_id in workspace_ids]


async def _resolve_azure_openai_deployment_model(
    credentials: Mapping[str, str], deployment_name: str
) -> str | None:
    """Query Azure OpenAI's deployment endpoint for the deployment's base model name."""
    base = (credentials.get("AZURE_API_BASE") or "").rstrip("/")
    version = credentials.get("AZURE_API_VERSION") or ""
    if not base or not version:
        return None
    headers: dict[str, str] = {}
    if api_key := credentials.get("AZURE_API_KEY"):
        headers["api-key"] = api_key
    elif ad_token := credentials.get("AZURE_AD_TOKEN"):
        headers["Authorization"] = f"Bearer {ad_token}"
    else:
        return None
    url = f"{base}/openai/deployments/{quote(deployment_name, safe='')}"
    try:
        async with create_outbound_http_client(
            timeout=_AZURE_PROBE_TIMEOUT_SECONDS
        ) as client:
            response = await client.get(
                url, params={"api-version": version}, headers=headers
            )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (httpx.HTTPError, DisallowedUrlError, ValueError) as exc:
        logger.warning(
            "Failed to resolve Azure OpenAI deployment model",
            deployment_name=deployment_name,
            error_type=type(exc).__name__,
        )
        return None
    if isinstance(payload, dict):
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


async def resolve_cloud_customer_model_id(
    session: AsyncSession,
    *,
    role: Role,
    model_provider: str,
    metadata: Mapping[str, Any],
    existing_metadata: Mapping[str, Any] | None = None,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Return ``metadata`` with customer-specific cloud IDs resolved when possible.

    On updates (``existing_metadata`` provided), only probes when the target
    identifier actually changed or no resolved model ID is stored yet. Releases
    the DB transaction before making any outbound network call.
    """
    del model_name
    resolved = dict(metadata)
    prior = existing_metadata or {}
    if model_provider == "bedrock" and needs_bedrock_profile_resolution(resolved):
        profile_id = resolved.get("inference_profile_id")
        unchanged_resolved = (
            existing_metadata is not None
            and profile_id == prior.get("inference_profile_id")
            and BEDROCK_FOUNDATION_MODEL_METADATA_KEY in prior
        )
        if isinstance(profile_id, str) and profile_id and not unchanged_resolved:
            creds = await get_org_provider_credentials(
                session, role=role, provider="bedrock"
            )
            if creds:
                external_ids = (
                    await _bedrock_role_external_ids(session, role)
                    if creds.get("AWS_ROLE_ARN")
                    else []
                )
                # Release the DB transaction before the outbound AWS call.
                await session.rollback()
                try:
                    client = await asyncio.to_thread(
                        create_bedrock_client, creds, external_ids=external_ids
                    )
                    foundation_id = await asyncio.to_thread(
                        resolve_profile_foundation_model_id, client, profile_id
                    )
                except (ValueError, BedrockError) as exc:
                    logger.warning(
                        "Failed to resolve Bedrock inference profile at save time",
                        error_type=type(exc).__name__,
                    )
                    foundation_id = None
                if foundation_id:
                    resolved[BEDROCK_FOUNDATION_MODEL_METADATA_KEY] = foundation_id
    elif model_provider == "azure_openai":
        deployment_name = resolved.get("deployment_name")
        unchanged_resolved = (
            existing_metadata is not None
            and deployment_name == prior.get("deployment_name")
            and AZURE_MODEL_ID_METADATA_KEY in prior
        )
        if (
            isinstance(deployment_name, str)
            and deployment_name
            and AZURE_MODEL_ID_METADATA_KEY not in resolved
            and not unchanged_resolved
        ):
            creds = await get_org_provider_credentials(
                session, role=role, provider="azure_openai"
            )
            if creds:
                # Release the DB transaction before the outbound HTTP probe.
                await session.rollback()
                azure_model_id = await _resolve_azure_openai_deployment_model(
                    creds, deployment_name
                )
                if azure_model_id:
                    resolved[AZURE_MODEL_ID_METADATA_KEY] = azure_model_id
    return resolved
