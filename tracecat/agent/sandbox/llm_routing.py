"""Service-backed routing plan materialization for the LLM socket proxy.

Kept separate from ``tracecat.agent.sandbox.llm_proxy`` so agent runtimes that
only import ``LLMSocketProxy`` do not eagerly pull in ``AgentManagementService``
and the rest of the backend service graph.
"""

from __future__ import annotations

from dataclasses import replace

from tracecat.agent.common.exceptions import (
    AgentPreparationError,
    AgentSandboxValidationError,
)
from tracecat.agent.gateway_credentials import provider_credentials_role
from tracecat.agent.gateway_providers import CUSTOM_MODEL_PROVIDER_SLUG
from tracecat.agent.sandbox.llm_proxy import (
    LLMRoute,
    LLMRoutingPlan,
    _normalize_passthrough_base_url,
)
from tracecat.agent.service import AgentManagementService
from tracecat.agent.tokens import verify_llm_token
from tracecat.auth.types import Role
from tracecat.logger import logger


async def materialize_routing_plan(
    plan: LLMRoutingPlan, role: Role | None, *, llm_token: str | None = None
) -> LLMRoutingPlan:
    """Return a copy of ``plan`` with direct-route credentials bound.

    Each route resolves its own preset's key, from ``llm_token``'s claims.

    Args:
        plan: Routing plan to materialize.
        role: Role whose workspace the direct routes resolve credentials for.
        llm_token: The run's LLM token, whose claims name each route's preset.

    Returns:
        Routing plan containing routes ready for request forwarding.

    Raises:
        AgentPreparationError: A route needs its preset id and ``llm_token``
            fails verification.
        AgentProviderCredentialsNotFoundError: A route's credentials no
            longer resolve.
        AgentSandboxValidationError: A route's credentials no longer give a
            passthrough endpoint.
    """
    direct_routes: dict[str, LLMRoute] = {}

    if plan.direct_routes and role is not None:
        claims = None
        # Only provider keys need the token, so an expired one cannot fail a custom route.
        if llm_token is not None and any(
            route.resolves_provider_keys for route in plan.direct_routes.values()
        ):
            try:
                claims = verify_llm_token(llm_token)
            except ValueError as exc:
                raise AgentPreparationError(
                    "The LLM token for this run is invalid or expired."
                ) from exc
        async with AgentManagementService.with_session(
            provider_credentials_role(
                workspace_id=role.workspace_id,
                organization_id=role.organization_id,
            )
        ) as svc:
            for route_key, route in plan.direct_routes.items():
                # Credentials follow the selected route, not the root execution.
                # This is what lets a passthrough root and passthrough subagent
                # use different custom-provider catalog entries in one run.
                runtime = await route.resolve_upstream(
                    svc,
                    preset_id=claims.route_preset_id(route_key) if claims else None,
                )
                provider = route.model_provider or CUSTOM_MODEL_PROVIDER_SLUG
                # Credentials changed since preparation; never send them to the old endpoint.
                if runtime is None or not runtime.passthrough or not runtime.base_url:
                    raise AgentSandboxValidationError(
                        f"The {provider} credentials no longer configure a "
                        "passthrough endpoint. Start a new turn."
                    )
                api_key = runtime.api_key
                authorization = f"Bearer {api_key}" if api_key else None
                if authorization is None:
                    logger.warning(
                        "Passthrough credentials not found",
                        route_key=route_key,
                        catalog_id=(
                            str(route.catalog_id) if route.catalog_id else None
                        ),
                    )
                else:
                    logger.info(
                        "Resolved passthrough upstream credentials",
                        route_key=route_key,
                        has_upstream_api_key=True,
                        catalog_id=(
                            str(route.catalog_id) if route.catalog_id else None
                        ),
                    )
                # A key rebound mid-run must go to its own endpoint, never the old one.
                direct_routes[route_key] = replace(
                    route,
                    base_url=_normalize_passthrough_base_url(runtime.base_url),
                    authorization=authorization,
                    upstream_model_name=runtime.model_name or route.upstream_model_name,
                )
    else:
        for route_key, route in plan.direct_routes.items():
            logger.warning(
                "Passthrough credentials not found",
                route_key=route_key,
                catalog_id=str(route.catalog_id) if route.catalog_id else None,
            )
            direct_routes[route_key] = replace(route, authorization=None)

    return LLMRoutingPlan(
        managed_route=replace(plan.managed_route, authorization=None),
        direct_routes=direct_routes,
    )
