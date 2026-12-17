"""Lightweight direct LLM calls against the org's default model.

Single-turn, no tools, no agent runtime. Used for best-effort background
tasks (e.g. auto-titling, AI suggestions) that need a cheap LLM call
without standing up a full agent session.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.common.config import TRACECAT__LITELLM_BASE_URL
from tracecat.agent.common.exceptions import AgentBudgetExceededError
from tracecat.agent.gateway_providers import resolve_gateway_provider_config
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.agent.service import AgentManagementService
from tracecat.agent.tokens import mint_llm_token
from tracecat.agent.usage.budget_service import AgentBudgetService
from tracecat.agent.usage.counters import resolve_session_usage_root
from tracecat.agent.usage.parsers import usage_from_chat_completions
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    BudgetScopes,
    LLMCallTarget,
    LLMUsage,
    LLMUsageClaim,
)
from tracecat.auth.types import Role
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.network import DisallowedUrlError
from tracecat.outbound import create_outbound_http_client


class LLMCompletionError(RuntimeError):
    """Raised when a lightweight LLM completion request fails."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedCompletionTarget:
    """Resolved default model routing and credentials for a lightweight completion.

    Built while a DB session is open so callers can close and release the DB
    connection before awaiting the outbound LLM HTTP request.
    """

    model_name: str
    model_provider: str
    catalog_id: uuid.UUID | None
    passthrough: bool
    credential_id: uuid.UUID | None
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)


async def resolve_default_model_target(
    *,
    session: AsyncSession,
    role: Role,
) -> ResolvedCompletionTarget:
    """Resolve the org's default model and credentials using ``session``.

    Raises:
        LLMCompletionError: If the workspace lacks access to the default model.
        TracecatNotFoundError: If the default model or credentials are missing.
    """
    svc = AgentManagementService(session, role)
    model_selection = await svc.get_default_model_selection()
    if model_selection is None:
        raise TracecatNotFoundError("No default model set")
    replacement = await AgentCatalogService(session).resolve_model_replacement(
        role=role,
        model_provider=model_selection.model_provider,
        model_name=model_selection.model_name,
        catalog_id=model_selection.catalog_id,
    )
    if replacement is not None:
        model_selection = model_selection.model_copy(
            update=replacement.selection_update()
        )
    try:
        resolved = await resolution.resolve_provider_credentials(
            session,
            role=role,
            provider=model_selection.model_provider,
            preset_id=None,
            catalog_id=model_selection.catalog_id,
            checks=CredentialChecks(),
        )
    except TracecatAuthorizationError as e:
        raise LLMCompletionError(
            f"Workspace does not have access to the default model: {e}"
        ) from e

    gateway_runtime = resolve_gateway_provider_config(
        model_selection.model_provider, resolved.values
    )
    if gateway_runtime is not None and gateway_runtime.passthrough:
        return ResolvedCompletionTarget(
            model_name=gateway_runtime.model_name or model_selection.model_name,
            model_provider=model_selection.model_provider,
            catalog_id=model_selection.catalog_id,
            passthrough=True,
            base_url=gateway_runtime.base_url,
            api_key=gateway_runtime.api_key,
            credential_id=resolved.key_id,
        )
    return ResolvedCompletionTarget(
        model_name=model_selection.model_name,
        model_provider=model_selection.model_provider,
        catalog_id=model_selection.catalog_id,
        passthrough=False,
        credential_id=resolved.key_id,
    )


async def complete_with_target(
    *,
    target: ResolvedCompletionTarget,
    prompt: str,
    system_prompt: str,
    role: Role,
    agent_session_id: uuid.UUID,
    max_tokens: int | None = None,
    timeout_seconds: float = 8.0,
) -> str:
    """Execute a single-turn LLM completion against a pre-resolved target.

    Holds no database session during the provider call; callers should release
    theirs first. Passthrough usage is then recorded in a short session of its own.

    Raises:
        AgentModelUnpricedError: If a passthrough model lacks catalog pricing
            under an active USD budget.
        LLMCompletionError: If the provider request fails, returns an
            unexpected response, exceeds a budget cap, or the model
            configuration is invalid.
        TracecatAuthorizationError: If ``role`` has no workspace or
            organization ID.
    """
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Role has no workspace_id")
    if role.organization_id is None:
        raise TracecatAuthorizationError("Role has no organization_id")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]
    # Stamp idempotency key and partition timestamp before the provider call.
    call_id = uuid.uuid4()
    call_created_at = datetime.now(UTC)
    try:
        async with asyncio.timeout(timeout_seconds):
            root_session_id, root_preset_id = await _prepare_completion_budget(
                role=role,
                agent_session_id=agent_session_id,
                catalog_id=target.catalog_id,
                credential_id=target.credential_id,
                enforce_direct_budget=target.passthrough,
            )
            usage_claim = LLMUsageClaim(
                user_id=role.user_id,
                root_session_id=root_session_id,
                root_preset_id=root_preset_id,
            )
            if target.passthrough:
                resp, usage = await _call_passthrough(
                    messages=messages,
                    model_name=target.model_name,
                    base_url=target.base_url,
                    api_key=target.api_key,
                    max_tokens=max_tokens,
                    timeout_seconds=timeout_seconds,
                )
            else:
                token = mint_llm_token(
                    workspace_id=role.workspace_id,
                    organization_id=role.organization_id,
                    session_id=agent_session_id,
                    model=target.model_name,
                    provider=target.model_provider,
                    catalog_id=target.catalog_id,
                    usage=usage_claim,
                )
                usage = None
                resp = await _call_litellm(
                    messages=messages,
                    model=get_litellm_route_model(
                        model_name=target.model_name,
                        model_provider=target.model_provider,
                        passthrough=False,
                    ),
                    token=token,
                    max_tokens=max_tokens,
                    timeout_seconds=timeout_seconds,
                )
    except TimeoutError as e:
        raise LLMCompletionError("Timed out while waiting for LLM completion") from e
    except httpx.HTTPStatusError as e:
        detail = e.response.text[:500].strip()
        message = f"LLM provider returned HTTP {e.response.status_code}"
        if detail:
            message = f"{message}: {detail}"
        raise LLMCompletionError(message) from e
    except httpx.RequestError as e:
        raise LLMCompletionError(f"LLM request failed: {e}") from e
    except (TracecatValidationError, DisallowedUrlError) as e:
        detail = str(e) or "model configuration failed validation"
        raise LLMCompletionError(f"LLM model configuration is invalid: {detail}") from e
    except AgentBudgetExceededError as e:
        raise LLMCompletionError(str(e)) from e

    if usage is not None:
        # Managed calls are recorded by the gateway from the minted token.
        await record_llm_usage(
            usage_claim.attribution(
                session_id=agent_session_id,
                workspace_id=role.workspace_id,
                organization_id=role.organization_id,
            ),
            service_id=role.service_id,
            target=LLMCallTarget(
                model_provider=target.model_provider,
                model_name=target.model_name,
                catalog_id=target.catalog_id,
                credential_id=target.credential_id,
            ),
            usage=usage,
            call_id=call_id,
            created_at=call_created_at,
        )
    return resp


async def complete(
    *,
    prompt: str,
    system_prompt: str,
    session: AsyncSession,
    role: Role,
    agent_session_id: uuid.UUID,
    max_tokens: int | None = None,
    timeout_seconds: float = 8.0,
) -> str:
    """Single-turn LLM completion against the org's default model.

    Resolves the default model and credentials internally. Routes through
    LiteLLM (normal) or directly to the upstream (passthrough). Returns
    the raw text content. Usage is recorded against ``agent_session_id``.

    Raises:
        AgentModelUnpricedError: If a passthrough model lacks catalog pricing
            under an active USD budget.
        LLMCompletionError: If the provider request fails, returns an
            unexpected response, exceeds a budget cap, the model configuration
            is invalid, or the workspace lacks access to the model.
        TracecatNotFoundError: If the default model or credentials are missing.
    """
    target = await resolve_default_model_target(session=session, role=role)
    return await complete_with_target(
        target=target,
        prompt=prompt,
        system_prompt=system_prompt,
        role=role,
        agent_session_id=agent_session_id,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
    )


async def _prepare_completion_budget(
    *,
    role: Role,
    agent_session_id: uuid.UUID,
    catalog_id: uuid.UUID | None,
    credential_id: uuid.UUID | None,
    enforce_direct_budget: bool,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """Resolve root session/preset attribution and enforce direct hard budgets in one short session."""
    if role.organization_id is None or role.workspace_id is None:
        return agent_session_id, None
    async with AgentBudgetService.with_session(role=role) as service:
        root_session_id, root_preset_id = await resolve_session_usage_root(
            service.session,
            workspace_id=role.workspace_id,
            session_id=agent_session_id,
        )
        if enforce_direct_budget:
            scopes = BudgetScopes.resolve(
                organization_id=role.organization_id,
                workspace_id=role.workspace_id,
                session_id=agent_session_id,
                root_session_id=root_session_id,
                root_preset_id=root_preset_id,
                credential_id=credential_id,
            )
            await service.check_hard_budget_before_call(
                scopes,
                catalog_id=catalog_id,
            )
    return root_session_id, root_preset_id


async def _call_litellm(
    *,
    messages: list[dict[str, str]],
    model: str,
    token: str,
    max_tokens: int | None,
    timeout_seconds: float,
) -> str:
    # The gateway replaces ``model`` with the token's; it names LiteLLM's route.
    body: dict[str, Any] = {"model": model, "messages": messages}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        resp = await client.post(
            f"{TRACECAT__LITELLM_BASE_URL.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )
        resp.raise_for_status()
    content, _ = _read_chat_completion(resp)
    return content


async def _call_passthrough(
    *,
    messages: list[dict[str, str]],
    model_name: str,
    base_url: str | None,
    api_key: str | None,
    max_tokens: int | None,
    timeout_seconds: float,
) -> tuple[str, LLMUsage | None]:
    """Return the completion text and the response's usage, if reported."""
    if not base_url:
        raise TracecatValidationError("Passthrough base URL is required")
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    async with create_outbound_http_client(
        origin_url=base_url, timeout=timeout_seconds
    ) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
    content, usage = _read_chat_completion(resp)
    if usage is None:
        return content, None
    return content, usage_from_chat_completions(usage)


def _read_chat_completion(
    resp: httpx.Response,
) -> tuple[str, Mapping[str, Any] | None]:
    """Return a chat completion's text content and ``usage`` object, if any."""
    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise LLMCompletionError("LLM completion response was malformed") from e
    if content is None:
        content = ""
    if not isinstance(content, str):
        raise LLMCompletionError("LLM completion response content was not text")
    usage = data.get("usage")
    return content, usage if isinstance(usage, dict) else None
