"""HTTP-level tests for named LLM provider key routes."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from tracecat.agent.exceptions import (
    ProviderKeyAlreadyBoundError,
    ProviderKeyCheckError,
    ProviderKeyCheckErrorCode,
    ProviderKeyNameTakenError,
)
from tracecat.agent.provider_key import router as provider_key_router
from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingRead,
    AgentProviderKeyRead,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import ORG_MEMBER_SCOPES
from tracecat.contexts import ctx_role
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import PaginationError, PaginationErrorCode

KEY_ID = uuid.uuid4()
WORKSPACE_ID = uuid.uuid4()
PRESET_ID = uuid.uuid4()
WORKSPACE_BIND = {"key_id": str(KEY_ID), "workspace_id": str(WORKSPACE_ID)}
PRESET_BIND = WORKSPACE_BIND | {"preset_id": str(PRESET_ID)}
WORKSPACE_BLOCK = {"provider": "openai", "workspace_id": str(WORKSPACE_ID)}
CREATE_BODY = {
    "provider": "openai",
    "name": "SOC budget",
    "credentials": {"OPENAI_API_KEY": "sk-plaintext"},
}


@pytest.fixture
def mock_service() -> Iterator[AsyncMock]:
    service = AsyncMock()
    with patch.object(
        provider_key_router, "AgentProviderKeyService", return_value=service
    ):
        yield service


@pytest.mark.anyio
async def test_create_key_response_omits_values(
    client: TestClient, test_admin_role: Role, mock_service: AsyncMock
) -> None:
    now = datetime.now(UTC)
    mock_service.create_key.return_value = AgentProviderKeyRead(
        id=KEY_ID,
        provider="openai",
        name="SOC budget",
        auth_method=ProviderKeyAuthMethod.API_KEY,
        credential_keys=["OPENAI_API_KEY"],
        created_at=now,
        updated_at=now,
    )

    response = client.post("/organization/agent-provider-keys", json=CREATE_BODY)

    assert response.status_code == status.HTTP_201_CREATED
    body = response.json()
    # A literal set, so any new response field, such as a value, fails here.
    assert body.keys() == {
        "id",
        "provider",
        "name",
        "auth_method",
        "credential_keys",
        "is_corrupted",
        "workload_identity",
        "created_at",
        "updated_at",
    }
    assert body["credential_keys"] == ["OPENAI_API_KEY"]
    params = mock_service.create_key.await_args.args[0]
    assert params.credentials["OPENAI_API_KEY"].get_secret_value() == "sk-plaintext"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "payload", "service_method", "error", "status_code"),
    [
        pytest.param(
            "POST",
            "/organization/agent-provider-keys",
            CREATE_BODY,
            "create_key",
            ProviderKeyNameTakenError("taken"),
            status.HTTP_409_CONFLICT,
            id="create-name-taken",
        ),
        pytest.param(
            "POST",
            "/organization/agent-provider-keys",
            CREATE_BODY,
            "create_key",
            TracecatValidationError("Missing required credential fields"),
            status.HTTP_400_BAD_REQUEST,
            id="create-invalid-fields",
        ),
        pytest.param(
            "PATCH",
            f"/organization/agent-provider-keys/{KEY_ID}",
            {"name": "renamed"},
            "update_key",
            TracecatNotFoundError("missing"),
            status.HTTP_404_NOT_FOUND,
            id="update-not-found",
        ),
        pytest.param(
            "DELETE",
            f"/organization/agent-provider-keys/{KEY_ID}",
            None,
            "delete_key",
            TracecatNotFoundError("missing"),
            status.HTTP_404_NOT_FOUND,
            id="delete-not-found",
        ),
        pytest.param(
            "POST",
            "/organization/agent-provider-key-bindings",
            WORKSPACE_BIND,
            "create_binding",
            ProviderKeyAlreadyBoundError("bound"),
            status.HTTP_409_CONFLICT,
            id="bind-already-bound",
        ),
        pytest.param(
            "PUT",
            f"/organization/agent-provider-key-bindings/{KEY_ID}",
            {"key_id": str(KEY_ID)},
            "replace_binding_key",
            TracecatValidationError("wrong provider"),
            status.HTTP_400_BAD_REQUEST,
            id="replace-wrong-provider",
        ),
        pytest.param(
            "DELETE",
            f"/organization/agent-provider-key-bindings/{KEY_ID}",
            None,
            "delete_binding",
            TracecatNotFoundError("missing"),
            status.HTTP_404_NOT_FOUND,
            id="unbind-not-found",
        ),
    ],
)
async def test_provider_key_errors_map_to_http_status(
    client: TestClient,
    test_admin_role: Role,
    mock_service: AsyncMock,
    method: str,
    path: str,
    payload: dict[str, object] | None,
    service_method: str,
    error: Exception,
    status_code: int,
) -> None:
    getattr(mock_service, service_method).side_effect = error

    response = client.request(method, path, json=payload)

    assert response.status_code == status_code
    assert response.json()["detail"] == str(error)


@pytest.mark.anyio
async def test_provider_key_check_error_returns_structured_detail(
    client: TestClient, test_admin_role: Role, mock_service: AsyncMock
) -> None:
    mock_service.create_key.side_effect = ProviderKeyCheckError(
        "OpenAI didn't accept this API key.",
        code=ProviderKeyCheckErrorCode.INVALID_KEY,
        field="OPENAI_API_KEY",
    )

    response = client.post("/organization/agent-provider-keys", json=CREATE_BODY)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"]["code"] == "provider_key_invalid"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "target", [{}, {"preset_id": str(PRESET_ID)}], ids=["no-target", "no-workspace"]
)
async def test_binding_requires_a_workspace(
    client: TestClient, test_admin_role: Role, target: dict[str, str]
) -> None:
    response = client.post(
        "/organization/agent-provider-key-bindings",
        json={"key_id": str(KEY_ID), **target},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        pytest.param(
            "POST",
            "/organization/agent-provider-key-bindings",
            WORKSPACE_BIND,
            id="bind-workspace",
        ),
        pytest.param(
            "POST",
            "/organization/agent-provider-key-bindings",
            PRESET_BIND,
            id="bind-preset",
        ),
        pytest.param(
            "PUT",
            f"/organization/agent-provider-key-bindings/{KEY_ID}",
            {"key_id": str(KEY_ID)},
            id="replace",
        ),
        pytest.param(
            "DELETE",
            f"/organization/agent-provider-key-bindings/{KEY_ID}",
            None,
            id="unbind",
        ),
        pytest.param(
            "POST",
            "/organization/agent-provider-key-bindings",
            WORKSPACE_BLOCK,
            id="block-default",
        ),
    ],
)
async def test_writes_require_org_level_agent_update(
    client: TestClient,
    test_admin_role: Role,
    method: str,
    path: str,
    payload: dict[str, str] | None,
) -> None:
    # Org members lack org-level agent:read and agent:update.
    member = test_admin_role.model_copy(
        update={"workspace_id": None, "scopes": ORG_MEMBER_SCOPES}
    )
    token = ctx_role.set(member)
    try:
        with patch.object(
            provider_key_router, "AgentProviderKeyService"
        ) as MockService:
            response = client.request(method, path, json=payload)
    finally:
        ctx_role.reset(token)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    MockService.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "preset_id", "key_id"),
    [
        (WORKSPACE_BIND, None, KEY_ID),
        (PRESET_BIND, PRESET_ID, KEY_ID),
        (WORKSPACE_BLOCK, None, None),
    ],
    ids=["workspace", "preset", "block-default"],
)
async def test_org_admin_binds_with_one_service_call(
    client: TestClient,
    test_admin_role: Role,
    mock_service: AsyncMock,
    payload: dict[str, str],
    preset_id: uuid.UUID | None,
    key_id: uuid.UUID | None,
) -> None:
    mock_service.create_binding.return_value = AgentProviderKeyBindingRead(
        id=uuid.uuid4(),
        key_id=key_id,
        provider="openai",
        preset_id=preset_id,
        workspace_id=WORKSPACE_ID,
        created_at=datetime.now(UTC),
    )

    response = client.post("/organization/agent-provider-key-bindings", json=payload)

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json()["workspace_id"] == str(WORKSPACE_ID)
    assert response.json()["key_id"] == (str(key_id) if key_id else None)
    params = mock_service.create_binding.await_args.args[0]
    assert (params.workspace_id, params.preset_id, params.key_id) == (
        WORKSPACE_ID,
        preset_id,
        key_id,
    )


@pytest.mark.anyio
async def test_org_admin_replaces_a_binding_key_with_one_service_call(
    client: TestClient, test_admin_role: Role, mock_service: AsyncMock
) -> None:
    binding_id, new_key_id = uuid.uuid4(), uuid.uuid4()
    mock_service.replace_binding_key.return_value = AgentProviderKeyBindingRead(
        id=binding_id,
        key_id=new_key_id,
        provider="openai",
        preset_id=None,
        workspace_id=WORKSPACE_ID,
        created_at=datetime.now(UTC),
    )

    response = client.put(
        f"/organization/agent-provider-key-bindings/{binding_id}",
        json={"key_id": str(new_key_id)},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["key_id"] == str(new_key_id)
    called_id, params = mock_service.replace_binding_key.await_args.args
    assert (called_id, params.key_id) == (binding_id, new_key_id)


@pytest.mark.anyio
async def test_unbind_takes_only_the_binding_id(
    client: TestClient, test_admin_role: Role, mock_service: AsyncMock
) -> None:
    response = client.delete(f"/organization/agent-provider-key-bindings/{KEY_ID}")

    assert response.status_code == status.HTTP_204_NO_CONTENT
    mock_service.delete_binding.assert_awaited_once_with(KEY_ID)


@pytest.mark.anyio
async def test_bad_cursor_returns_a_readable_message(
    client: TestClient, test_admin_role: Role, mock_service: AsyncMock
) -> None:
    mock_service.list_keys.side_effect = PaginationError(
        "Invalid pagination cursor", code=PaginationErrorCode.INVALID_CURSOR
    )

    response = client.get("/organization/agent-provider-keys?cursor=not-a-cursor")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Invalid pagination cursor"
