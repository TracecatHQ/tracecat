"""Best-effort save-time resolution and retarget rules for cloud catalog rows.

Bedrock application inference profile ARNs and custom-named Azure OpenAI
deployments do not name their underlying model. Callers read credentials on
their DB session, release the transaction, then call ``probe_cloud_customer_model_id``
so no DB transaction is ever held open across an outbound cloud probe.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.bedrock import (
    BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
    BEDROCK_SUBSCRIPTION_METADATA_KEY,
    BedrockError,
    create_bedrock_client,
    resolve_profile_foundation_model_id,
)
from tracecat.agent.catalog.cloud_matching import needs_bedrock_profile_resolution
from tracecat.agent.catalog.types import AZURE_MODEL_ID_METADATA_KEY
from tracecat.agent.gateway_credentials import get_org_provider_credentials
from tracecat.auth.types import Role
from tracecat.db.models import Workspace
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client

_AZURE_PROBE_TIMEOUT_SECONDS = 10.0
_BEDROCK_ROLE_WORKSPACE_LIMIT = 5


@dataclass(frozen=True, slots=True)
class CloudRetargetReset:
    """Trigger keys whose change invalidates cached cloud target keys on update."""

    trigger_keys: frozenset[str]
    reset_keys: tuple[str, ...]


CLOUD_RETARGET_RESETS: dict[str, CloudRetargetReset] = {
    "bedrock": CloudRetargetReset(
        trigger_keys=frozenset({"inference_profile_id", "model_id"}),
        reset_keys=(
            BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
            BEDROCK_SUBSCRIPTION_METADATA_KEY,
        ),
    ),
    "azure_openai": CloudRetargetReset(
        trigger_keys=frozenset({"deployment_name"}),
        reset_keys=(AZURE_MODEL_ID_METADATA_KEY,),
    ),
}


def cloud_target_changed(
    model_provider: str,
    incoming: Mapping[str, Any],
    existing: Mapping[str, Any],
) -> bool:
    """Whether ``incoming`` changes any cloud target identifier relative to ``existing``."""
    retarget = CLOUD_RETARGET_RESETS.get(model_provider)
    if retarget is None:
        return False
    return any(
        key in incoming and incoming[key] != existing.get(key)
        for key in retarget.trigger_keys
    )


def clear_stale_cloud_target_keys(
    model_provider: str,
    current_metadata: Mapping[str, Any],
    incoming_metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Drop cached cloud target keys when a trigger key changed and incoming omits them."""
    cleaned = dict(current_metadata)
    if not incoming_metadata:
        return cleaned
    retarget = CLOUD_RETARGET_RESETS.get(model_provider)
    if retarget is not None and cloud_target_changed(
        model_provider, incoming_metadata, current_metadata
    ):
        for key in retarget.reset_keys:
            if key not in incoming_metadata:
                cleaned.pop(key, None)
    return cleaned


@dataclass(frozen=True, slots=True)
class CloudModelProbe:
    """Credentials and target ID prepared for an outbound cloud probe (no DB session)."""

    model_provider: str
    target_value: str
    credentials: Mapping[str, str]
    bedrock_external_ids: tuple[str, ...] = ()


async def _bedrock_role_external_ids(
    session: AsyncSession, role: Role
) -> tuple[str, ...]:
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
    return tuple(build_workspace_external_id(ws_id) for ws_id in workspace_ids)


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


async def load_cloud_model_probe(
    session: AsyncSession,
    *,
    role: Role,
    model_provider: str,
    metadata: Mapping[str, Any],
    existing_metadata: Mapping[str, Any] | None = None,
) -> CloudModelProbe | None:
    """Read org credentials if ``metadata`` needs an outbound cloud probe, else ``None``.

    On updates (``existing_metadata`` provided), skips probing when the target
    key did not change and a resolved model ID is already stored. Never commits
    or rolls back ``session``.
    """
    prior = existing_metadata or {}
    target_changed = existing_metadata is None or cloud_target_changed(
        model_provider, metadata, prior
    )
    if model_provider == "bedrock" and needs_bedrock_profile_resolution(metadata):
        profile_id = metadata.get("inference_profile_id")
        already_resolved = (
            not target_changed and BEDROCK_FOUNDATION_MODEL_METADATA_KEY in prior
        )
        if not isinstance(profile_id, str) or not profile_id or already_resolved:
            return None
        creds = await get_org_provider_credentials(
            session, role=role, provider="bedrock"
        )
        if not creds:
            return None
        external_ids = (
            await _bedrock_role_external_ids(session, role)
            if creds.get("AWS_ROLE_ARN")
            else ()
        )
        return CloudModelProbe(
            model_provider="bedrock",
            target_value=profile_id,
            credentials=creds,
            bedrock_external_ids=external_ids,
        )
    if model_provider == "azure_openai":
        deployment_name = metadata.get("deployment_name")
        already_resolved = not target_changed and AZURE_MODEL_ID_METADATA_KEY in prior
        if (
            not isinstance(deployment_name, str)
            or not deployment_name
            or AZURE_MODEL_ID_METADATA_KEY in metadata
            or already_resolved
        ):
            return None
        creds = await get_org_provider_credentials(
            session, role=role, provider="azure_openai"
        )
        if not creds:
            return None
        return CloudModelProbe(
            model_provider="azure_openai",
            target_value=deployment_name,
            credentials=creds,
        )
    return None


async def probe_cloud_customer_model_id(
    probe: CloudModelProbe,
) -> tuple[str, str] | None:
    """Run the outbound cloud API call for ``probe`` and return ``(metadata_key, model_id)``."""
    if probe.model_provider == "bedrock":
        try:
            client = await asyncio.to_thread(
                create_bedrock_client,
                probe.credentials,
                external_ids=list(probe.bedrock_external_ids),
            )
            foundation_id = await asyncio.to_thread(
                resolve_profile_foundation_model_id, client, probe.target_value
            )
        except (ValueError, BedrockError) as exc:
            logger.warning(
                "Failed to resolve Bedrock inference profile at save time",
                error_type=type(exc).__name__,
            )
            return None
        return (
            (BEDROCK_FOUNDATION_MODEL_METADATA_KEY, foundation_id)
            if foundation_id
            else None
        )
    if probe.model_provider == "azure_openai":
        azure_model_id = await _resolve_azure_openai_deployment_model(
            probe.credentials, probe.target_value
        )
        return (AZURE_MODEL_ID_METADATA_KEY, azure_model_id) if azure_model_id else None
    return None
