"""Service-backed routing plan materialization for the LLM socket proxy.

Kept separate from ``tracecat.agent.sandbox.llm_proxy`` so agent runtimes that
only import ``LLMSocketProxy`` do not eagerly pull in ``AgentManagementService``
and the rest of the backend service graph.
"""

from __future__ import annotations

from dataclasses import replace

from tracecat.agent.common.exceptions import AgentSandboxValidationError
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
    strip_openai_version_suffix,
)
from tracecat.agent.provider_key.resolution import provider_credentials_role
from tracecat.agent.sandbox.llm_proxy import LLMRoute, LLMRoutingPlan
from tracecat.agent.service import AgentManagementService
from tracecat.auth.types import Role
from tracecat.logger import logger


async def materialize_routing_plan(
    plan: LLMRoutingPlan, role: Role | None
) -> LLMRoutingPlan:
    """Return a copy of ``plan`` with direct-route credentials bound.

    Each route resolves its own preset's key.

    Args:
        plan: Routing plan to materialize.
        role: Role whose workspace the direct routes resolve credentials for.

    Returns:
        Routing plan containing routes ready for request forwarding.

    Raises:
        AgentProviderCredentialsNotFoundError: A route's credentials no
            longer resolve.
        AgentSandboxValidationError: A route's credentials no longer give a
            passthrough endpoint.
    """
    direct_routes: dict[str, LLMRoute] = {}

    if plan.direct_routes and role is not None:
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
                runtime = await route.resolve_upstream(svc.session, role=svc.role)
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
                    base_url=strip_openai_version_suffix(runtime.base_url),
                    authorization=authorization,
                    upstream_model_name=runtime.model_name or route.upstream_model_name,
                    credential_id=runtime.credential_id,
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
        max_input_tokens_by_model=plan.max_input_tokens_by_model,
        reasoning_by_model=plan.reasoning_by_model,
    )
