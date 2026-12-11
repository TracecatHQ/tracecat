"""Service-backed routing plan materialization for the LLM socket proxy.

Kept separate from ``tracecat.agent.sandbox.llm_proxy`` so agent runtimes that
only import ``LLMSocketProxy`` do not eagerly pull in ``AgentManagementService``
and the rest of the backend service graph.
"""

from __future__ import annotations

from dataclasses import replace

from tracecat.agent.sandbox.llm_proxy import LLMRoutingPlan
from tracecat.agent.service import AgentManagementService
from tracecat.auth.types import Role
from tracecat.logger import logger


async def materialize_routing_plan(
    plan: LLMRoutingPlan, role: Role | None
) -> LLMRoutingPlan:
    """Return a copy of ``plan`` with direct-route credentials bound.

    Args:
        plan: Routing plan to materialize.
        role: Role used to fetch provider API keys for direct routes.

    Returns:
        Routing plan containing routes ready for request forwarding.
    """
    direct_authorizations: dict[str, str | None] = {}

    if plan.direct_routes and role is not None:
        async with AgentManagementService.with_session(role) as svc:
            for route_key, route in plan.direct_routes.items():
                # Credentials follow the selected route, not the root execution.
                # This is what lets a passthrough root and passthrough subagent
                # use different custom-provider catalog entries in one run.
                api_key = await route.resolve_api_key(svc)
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
                direct_authorizations[route_key] = authorization
    elif plan.direct_routes:
        for route_key, route in plan.direct_routes.items():
            logger.warning(
                "Passthrough credentials not found",
                route_key=route_key,
                catalog_id=str(route.catalog_id) if route.catalog_id else None,
            )
            direct_authorizations[route_key] = None

    return LLMRoutingPlan(
        managed_route=replace(plan.managed_route, authorization=None),
        direct_routes={
            route_key: replace(
                route, authorization=direct_authorizations.get(route_key)
            )
            for route_key, route in plan.direct_routes.items()
        },
        max_input_tokens_by_model=plan.max_input_tokens_by_model,
        reasoning_by_model=plan.reasoning_by_model,
    )
