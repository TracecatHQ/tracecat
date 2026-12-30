"""HTTP tests for the known-hypothesis cards routes."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from tracecat.auth.types import Role
from tracecat.authz.scopes import VIEWER_SCOPES
from tracecat.contexts import ctx_role
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.triage.cards.service import HypothesisCardService
from tracecat.triage.enums import (
    EvidenceLevel,
    HypothesisCardSource,
    HypothesisKind,
    MitreTactic,
)
from tracecat.triage.schemas import HypothesisCardPage, HypothesisCardRead


def _card(**overrides: object) -> HypothesisCardRead:
    fields: dict[str, object] = {
        "id": uuid.uuid4(),
        "slug": "encoded_powershell",
        "title": "Encoded PowerShell",
        "description": "Base64 command line",
        "kind": HypothesisKind.MALICIOUS,
        "mitre_tactic": MitreTactic.EXECUTION,
        "mitre_technique": "T1059",
        "log_source": "windows / process_creation",
        "false_positives": [],
        "level": EvidenceLevel.HIGH,
        "enabled": True,
        "source": HypothesisCardSource.CUSTOM,
        "reference": None,
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        **overrides,
    }
    return HypothesisCardRead.model_validate(fields)


@pytest.mark.anyio
async def test_list_passes_filters_to_the_service(
    client: TestClient, test_admin_role: Role
) -> None:
    card = _card()
    page = HypothesisCardPage(
        items=[card], next_cursor="next", prev_cursor=None, total=7
    )
    with patch.object(
        HypothesisCardService, "list_cards", new_callable=AsyncMock, return_value=page
    ) as list_cards:
        response = client.get(
            "/hypothesis-cards",
            params={
                "workspace_id": str(test_admin_role.workspace_id),
                "search": "powershell",
                "mitre_tactic": "execution",
                "mitre_technique": "T1059",
                "level": "high",
                "enabled": "true",
                "source": "custom",
                "limit": 5,
            },
        )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert [item["slug"] for item in body["items"]] == ["encoded_powershell"]
    assert body["next_cursor"] == "next"
    assert body["total"] == 7
    assert list_cards.await_args is not None
    kwargs = list_cards.await_args.kwargs
    assert kwargs["page"].limit == 5
    assert kwargs["search"] == "powershell"
    assert kwargs["mitre_tactic"] == MitreTactic.EXECUTION
    assert kwargs["mitre_technique"] == "T1059"
    assert kwargs["level"] == EvidenceLevel.HIGH
    assert kwargs["enabled"] is True
    assert kwargs["source"] == HypothesisCardSource.CUSTOM


@pytest.mark.anyio
async def test_list_rejects_sub_technique_filter(
    client: TestClient, test_admin_role: Role
) -> None:
    with patch.object(
        HypothesisCardService, "list_cards", new_callable=AsyncMock
    ) as list_cards:
        response = client.get(
            "/hypothesis-cards",
            params={
                "workspace_id": str(test_admin_role.workspace_id),
                "mitre_technique": "T1059.001",
            },
        )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    list_cards.assert_not_awaited()


@pytest.mark.anyio
async def test_mitre_catalog_is_not_read_as_a_card_id(
    client: TestClient, test_admin_role: Role
) -> None:
    params = {"workspace_id": str(test_admin_role.workspace_id)}
    response = client.get("/hypothesis-cards/mitre", params=params)
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert [tactic["key"] for tactic in body["tactics"]] == [
        t.value for t in MitreTactic
    ]
    assert {"id": "T1059", "name": "Command and Scripting Interpreter"}.items() <= next(
        t for t in body["techniques"] if t["id"] == "T1059"
    ).items()

    response = client.get(
        "/hypothesis-cards/mitre",
        params={**params, "tactic": "impact", "search": "T14"},
    )
    techniques = response.json()["techniques"]
    assert techniques
    assert all("impact" in t["tactics"] and "T14" in t["id"] for t in techniques)


@pytest.mark.anyio
async def test_create_get_update_delete(
    client: TestClient, test_admin_role: Role
) -> None:
    card = _card()
    params = {"workspace_id": str(test_admin_role.workspace_id)}
    with (
        patch.object(
            HypothesisCardService,
            "create_card",
            new_callable=AsyncMock,
            return_value=card,
        ) as create_card,
        patch.object(
            HypothesisCardService, "get_card", new_callable=AsyncMock, return_value=card
        ) as get_card,
        patch.object(
            HypothesisCardService,
            "update_card",
            new_callable=AsyncMock,
            return_value=card,
        ) as update_card,
        patch.object(
            HypothesisCardService, "delete_card", new_callable=AsyncMock
        ) as delete_card,
    ):
        created = client.post(
            "/hypothesis-cards",
            params=params,
            json={
                "slug": "encoded_powershell",
                "title": "Encoded PowerShell",
                "mitre_tactic": "execution",
                "mitre_technique": "T1059",
            },
        )
        assert created.status_code == status.HTTP_201_CREATED
        assert created.json()["id"] == str(card.id)
        assert create_card.await_args is not None
        assert create_card.await_args.args[0].slug == "encoded_powershell"

        bad = client.post(
            "/hypothesis-cards",
            params=params,
            json={"slug": "x", "title": "X", "mitre_technique": "T1059.001"},
        )
        assert bad.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        got = client.get(f"/hypothesis-cards/{card.id}", params=params)
        assert got.status_code == status.HTTP_200_OK
        get_card.assert_awaited_once_with(card.id)

        updated = client.patch(
            f"/hypothesis-cards/{card.id}", params=params, json={"enabled": False}
        )
        assert updated.status_code == status.HTTP_200_OK
        assert update_card.await_args is not None
        card_id, update = update_card.await_args.args
        assert card_id == card.id
        assert update.model_dump(exclude_unset=True) == {"enabled": False}

        deleted = client.delete(f"/hypothesis-cards/{card.id}", params=params)
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        delete_card.assert_awaited_once_with(card.id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TracecatNotFoundError("missing"), status.HTTP_404_NOT_FOUND),
        (TracecatValidationError("bad technique"), status.HTTP_400_BAD_REQUEST),
        (
            TracecatConflictError(
                "Built-in hypothesis cards can only be enabled or disabled",
                detail={"code": "hypothesis_card_builtin", "fields": ["title"]},
            ),
            status.HTTP_409_CONFLICT,
        ),
    ],
)
async def test_service_errors_map_to_status_codes(
    client: TestClient, test_admin_role: Role, error: Exception, expected: int
) -> None:
    params = {"workspace_id": str(test_admin_role.workspace_id)}
    card_id = uuid.uuid4()
    with (
        patch.object(
            HypothesisCardService,
            "update_card",
            new_callable=AsyncMock,
            side_effect=error,
        ),
        patch.object(
            HypothesisCardService,
            "delete_card",
            new_callable=AsyncMock,
            side_effect=error,
        ),
    ):
        updated = client.patch(
            f"/hypothesis-cards/{card_id}", params=params, json={"title": "Changed"}
        )
        assert updated.status_code == expected
        if not isinstance(error, TracecatValidationError):
            deleted = client.delete(f"/hypothesis-cards/{card_id}", params=params)
            assert deleted.status_code == expected
    if isinstance(error, TracecatConflictError):
        assert updated.json()["detail"]["code"] == "hypothesis_card_builtin"


@pytest.mark.anyio
async def test_viewer_can_read_but_not_write(
    client: TestClient, test_admin_role: Role
) -> None:
    viewer = test_admin_role.model_copy(update={"scopes": VIEWER_SCOPES})
    params = {"workspace_id": str(viewer.workspace_id)}
    card_id = uuid.uuid4()
    token = ctx_role.set(viewer)
    try:
        with (
            patch.object(
                HypothesisCardService, "create_card", new_callable=AsyncMock
            ) as create_card,
            patch.object(
                HypothesisCardService, "update_card", new_callable=AsyncMock
            ) as update_card,
            patch.object(
                HypothesisCardService, "delete_card", new_callable=AsyncMock
            ) as delete_card,
        ):
            assert (
                client.get("/hypothesis-cards/mitre", params=params).status_code
                == status.HTTP_200_OK
            )
            responses = [
                client.post(
                    "/hypothesis-cards", params=params, json={"slug": "x", "title": "X"}
                ),
                client.patch(
                    f"/hypothesis-cards/{card_id}",
                    params=params,
                    json={"enabled": False},
                ),
                client.delete(f"/hypothesis-cards/{card_id}", params=params),
            ]
        assert [r.status_code for r in responses] == [status.HTTP_403_FORBIDDEN] * 3
        create_card.assert_not_awaited()
        update_card.assert_not_awaited()
        delete_card.assert_not_awaited()
    finally:
        ctx_role.reset(token)
