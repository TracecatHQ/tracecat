"""Trigger routes over HTTP: the entitlement gate and the error responses."""

import re
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import meteorjson as orjson
import pytest
from fastapi.testclient import TestClient

from tests._route_utils import EffectiveRoute, iter_effective_api_routes
from tracecat import config
from tracecat.api.app import app as api_app
from tracecat.auth.types import Role
from tracecat.authz.scopes import VIEWER_SCOPES
from tracecat.contexts import ctx_role
from tracecat.triggers.dependencies import require_event_sources_enabled
from tracecat.triggers.enums import TriggerErrorCode
from tracecat.triggers.exceptions import TriggerError, trigger_error_handler
from tracecat.triggers.schemas import EventSourceCreate
from tracecat.triggers.service import TriggersService

_PREFIXES = (
    "/workspaces/{workspace_id}/event-sources",
    "/workspaces/{workspace_id}/triggers",
)
ROUTES = [
    route
    for route in iter_effective_api_routes(api_app)
    if any(route.path == p or route.path.startswith(f"{p}/") for p in _PREFIXES)
]


def test_the_api_serves_the_trigger_routes() -> None:
    served = {(method, route.path) for route in ROUTES for method in route.methods}
    sources = "/workspaces/{workspace_id}/event-sources"
    triggers = "/workspaces/{workspace_id}/triggers"
    bindings = f"{triggers}/{{trigger_id}}/bindings"

    assert served == {
        ("GET", sources),
        ("POST", sources),
        ("GET", f"{sources}/managed-sns"),
        ("GET", f"{sources}/{{source_id}}"),
        ("PATCH", f"{sources}/{{source_id}}"),
        ("DELETE", f"{sources}/{{source_id}}"),
        ("GET", triggers),
        ("POST", triggers),
        ("GET", f"{triggers}/{{trigger_id}}"),
        ("PATCH", f"{triggers}/{{trigger_id}}"),
        ("DELETE", f"{triggers}/{{trigger_id}}"),
        ("POST", bindings),
        ("PATCH", f"{bindings}/{{binding_id}}"),
        ("DELETE", f"{bindings}/{{binding_id}}"),
        # A trigger's runs and stopped events, and the trigger behind a run.
        ("GET", f"{triggers}/{{trigger_id}}/runs"),
        ("GET", f"{triggers}/{{trigger_id}}/stopped-events"),
        ("GET", f"{triggers}/runs/origin"),
    }


SOURCE_ROUTES = [route for route in ROUTES if route.path.startswith(_PREFIXES[0])]
TRIGGER_ROUTES = [route for route in ROUTES if route.path.startswith(_PREFIXES[1])]


def _path(route: EffectiveRoute, role: Role) -> str:
    path = route.path.replace("{workspace_id}", str(role.workspace_id))
    return re.sub(r"\{[a-z_]+\}", str(uuid.uuid4()), path)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "route",
    SOURCE_ROUTES,
    ids=[f"{sorted(r.methods)} {r.path}" for r in SOURCE_ROUTES],
)
async def test_every_event_source_route_needs_the_entitlement(
    client: TestClient, test_admin_role: Role, route: EffectiveRoute
) -> None:
    [method] = route.methods
    is_org_entitled = AsyncMock(return_value=False)

    with patch("tracecat.tiers.access.is_org_entitled", new=is_org_entitled):
        response = client.request(method, _path(route, test_admin_role), json={})

    assert response.status_code == 403
    assert response.json()["type"] == "EntitlementRequired"
    is_org_entitled.assert_awaited()


@pytest.mark.parametrize(
    "route",
    TRIGGER_ROUTES,
    ids=[f"{sorted(r.methods)} {r.path}" for r in TRIGGER_ROUTES],
)
def test_trigger_routes_are_open_to_every_plan(route: EffectiveRoute) -> None:
    """The service checks each trigger kind's entitlement, not the router."""
    calls = {dep.call for dep in route.dependant.dependencies}

    assert require_event_sources_enabled not in calls


@pytest.mark.parametrize(
    "route",
    SOURCE_ROUTES,
    ids=[f"{sorted(r.methods)} {r.path}" for r in SOURCE_ROUTES],
)
def test_event_source_routes_carry_the_gate(route: EffectiveRoute) -> None:
    calls = {dep.call for dep in route.dependant.dependencies}

    assert require_event_sources_enabled in calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        (TriggerErrorCode.NOT_FOUND, 404),
        (TriggerErrorCode.CONFLICT, 409),
        (TriggerErrorCode.INVALID, 400),
    ],
)
async def test_trigger_errors_answer_with_their_status_and_code(
    code: TriggerErrorCode, status_code: int
) -> None:
    response = await trigger_error_handler(Mock(), TriggerError(code, "Wrong"))

    assert response.status_code == status_code
    body: dict[str, Any] = orjson.loads(response.body)
    assert body == {"detail": {"code": code.value, "message": "Wrong"}}


@pytest.mark.anyio
async def test_event_source_api_saves_and_shows_the_bucket_pin(
    client: TestClient, test_admin_role: Role
) -> None:
    """The route takes a bucket ARN, the service gets the name, and the
    response shows it; a value that is not a bucket is refused before the
    service runs."""
    path = f"/workspaces/{test_admin_role.workspace_id}/event-sources"
    topic = "arn:aws:sns:us-east-1:123456789012:bucket-events"
    now = "2026-11-27T00:00:00Z"
    saved: list[Any] = []

    async def _create(_: TriggersService, params: EventSourceCreate) -> Any:
        saved.append(params)
        return SimpleNamespace(
            id=uuid.uuid4(),
            kind="aws_sns",
            name=params.name,
            config=params.config.model_dump(
                mode="json", exclude={"kind"}, exclude_none=True
            ),
            status="online",
            provisioning_status="ready",
            provisioning_error=None,
            subscription_status="pending",
            subscription_ref=None,
            endpoint_token="t" * 43,
            created_at=now,
            updated_at=now,
        )

    entitled = AsyncMock(return_value=True)
    with (
        patch("tracecat.tiers.access.is_org_entitled", new=entitled),
        patch.object(TriggersService, "create_event_source", new=_create),
    ):
        created = client.post(
            path,
            json={
                "name": "bucket",
                "config": {
                    "kind": "aws_sns",
                    "topic_arn": topic,
                    "bucket": "arn:aws:s3:::uploads-bucket",
                },
            },
        )
        refused = client.post(
            path,
            json={
                "name": "bucket",
                "config": {"kind": "aws_sns", "topic_arn": topic, "bucket": "A/B"},
            },
        )

    assert created.status_code == 201, created.text
    assert created.json()["config"]["bucket"] == "uploads-bucket"
    assert created.json()["provisioning_status"] == "ready"
    assert created.json()["provisioning_error"] is None
    assert saved[0].config.bucket == "uploads-bucket"
    assert refused.status_code == 422
    assert len(saved) == 1


@pytest.mark.anyio
async def test_managed_sns_settings_route_reports_the_deployment_settings(
    client: TestClient, test_admin_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route answers before the `{source_id}` route can claim its path."""
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", True)
    monkeypatch.setattr(
        config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ("us-east-1", "eu-west-1")
    )
    path = f"/workspaces/{test_admin_role.workspace_id}/event-sources/managed-sns"

    with patch(
        "tracecat.tiers.access.is_org_entitled", new=AsyncMock(return_value=True)
    ):
        response = client.get(path)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "enabled": True,
        "allowed_regions": ["us-east-1", "eu-west-1"],
    }


@pytest.mark.anyio
async def test_delete_event_source_checks_scope_and_returns_status(
    client: TestClient, test_admin_role: Role
) -> None:
    """DELETE /event-sources/{id} requires trigger:delete, answers 204 on
    success, and surfaces TriggerError(CONFLICT) as 409."""
    source_id = uuid.uuid4()
    path = f"/workspaces/{test_admin_role.workspace_id}/event-sources/{source_id}"
    entitled = AsyncMock(return_value=True)

    # Viewer lacks trigger:delete -> 403 insufficient_scope.
    viewer = test_admin_role.model_copy(update={"scopes": VIEWER_SCOPES})
    token = ctx_role.set(viewer)
    try:
        with patch("tracecat.tiers.access.is_org_entitled", new=entitled):
            forbidden = client.delete(path)
    finally:
        ctx_role.reset(token)

    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "insufficient_scope"
    assert "trigger:delete" in forbidden.json()["error"]["missing_scopes"]

    # Admin with trigger:delete -> 204 when service succeeds, 409 on conflict.
    delete_ok = AsyncMock(return_value=None)
    with (
        patch("tracecat.tiers.access.is_org_entitled", new=entitled),
        patch.object(TriggersService, "delete_event_source", new=delete_ok),
    ):
        ok = client.delete(path)
    assert ok.status_code == 204
    delete_ok.assert_awaited_once_with(source_id)

    delete_conflict = AsyncMock(
        side_effect=TriggerError(
            TriggerErrorCode.CONFLICT,
            "Cannot delete this event source while 1 trigger uses it.",
        )
    )
    with (
        patch("tracecat.tiers.access.is_org_entitled", new=entitled),
        patch.object(TriggersService, "delete_event_source", new=delete_conflict),
    ):
        conflict = client.delete(path)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "conflict"
