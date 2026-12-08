"""HTTP-level tests for internal tables API endpoints."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from asyncpg import DuplicateColumnError, DuplicateTableError
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError

from tracecat import config
from tracecat.auth.types import Role
from tracecat.db.models import Table, TableColumn, Workspace
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import CursorPaginatedResponse
from tracecat.query.errors import (
    TracecatQueryOverflowError,
    TracecatQueryTimeoutError,
)
from tracecat.tables import internal_router as internal_tables_router
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.schemas import AggregateResponse


def _programming_error(cause: BaseException) -> ProgrammingError:
    error = ProgrammingError("", {}, cause)
    error.__cause__ = cause
    return error


@pytest.fixture
def mock_table(test_workspace: Workspace) -> Table:
    table = Table(
        id=uuid.UUID("ffffffff-ffff-4fff-ffff-ffffffffffff"),
        workspace_id=test_workspace.id,
        name="test_table",
        audit_enabled=True,
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        updated_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    table.columns = []
    return table


@pytest.fixture
def mock_table_column(mock_table: Table) -> TableColumn:
    column = TableColumn(
        id=uuid.UUID("eeeeeeee-eeee-4eee-eeee-eeeeeeeeeeee"),
        table_id=mock_table.id,
        name="score",
        type="NUMERIC",
        nullable=True,
        default=None,
    )
    column.table = mock_table
    mock_table.columns = [column]
    return column


@pytest.mark.anyio
async def test_internal_update_table_returns_metadata(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_table.name = "indicators_v2"
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.update_table.return_value = mock_table
        mock_svc.get_index.return_value = set()
        MockService.return_value = mock_svc

        response = action_gateway_client.patch(
            "/internal/tables/indicators",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "indicators_v2"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "id": str(mock_table.id),
        "name": "indicators_v2",
        "audit_enabled": True,
        "columns": [],
    }


@pytest.mark.anyio
async def test_internal_update_table_duplicate_name_returns_409(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.update_table.side_effect = _programming_error(
            DuplicateTableError("relation already exists: internal details")
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.patch(
            "/internal/tables/indicators",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "indicators_v2"},
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["detail"] == "Table already exists"


@pytest.mark.anyio
async def test_internal_create_column_returns_refreshed_metadata(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    mock_table_column: TableColumn,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.create_column.return_value = mock_table_column
        mock_svc.get_table.return_value = mock_table
        mock_svc.get_index.return_value = {"score"}
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/columns",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "score", "type": "NUMERIC"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "id": str(mock_table.id),
        "name": mock_table.name,
        "audit_enabled": True,
        "columns": [
            {
                "id": str(mock_table_column.id),
                "name": "score",
                "type": "NUMERIC",
                "nullable": True,
                "default": None,
                "is_index": True,
                "options": None,
            }
        ],
    }
    mock_svc.get_table.assert_awaited_once_with(
        mock_table.id,
        populate_existing=True,
    )


@pytest.mark.anyio
async def test_internal_create_column_duplicate_name_returns_409(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.create_column.side_effect = _programming_error(
            DuplicateColumnError("column already exists: internal details")
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/columns",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "score", "type": "NUMERIC"},
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["detail"] == "Column already exists"


@pytest.mark.anyio
async def test_internal_create_column_unexpected_db_error_is_sanitized(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.create_column.side_effect = _programming_error(
            RuntimeError("raw database details")
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/columns",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "score", "type": "NUMERIC"},
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["detail"] == "An error occurred while creating the column"


@pytest.mark.anyio
async def test_internal_update_column_404s_when_column_missing(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        MockService.return_value = mock_svc

        response = action_gateway_client.patch(
            f"/internal/tables/{mock_table.name}/columns/missing",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"nullable": False},
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert (
        response.json()["detail"] == "Column 'missing' not found in table 'test_table'"
    )


@pytest.mark.anyio
async def test_internal_update_column_normalizes_path_name(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    mock_table_column: TableColumn,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.update_column.return_value = mock_table_column
        mock_svc.get_table.return_value = mock_table
        mock_svc.get_index.return_value = set()
        MockService.return_value = mock_svc

        response = action_gateway_client.patch(
            f"/internal/tables/{mock_table.name}/columns/Score",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"nullable": False},
        )

    assert response.status_code == status.HTTP_200_OK
    mock_svc.update_column.assert_awaited_once()
    assert mock_svc.update_column.await_args.args[0] is mock_table_column


@pytest.mark.anyio
async def test_internal_delete_column_normalizes_path_name(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    mock_table_column: TableColumn,
) -> None:
    refreshed_table = Table(
        id=mock_table.id,
        workspace_id=mock_table.workspace_id,
        name=mock_table.name,
        audit_enabled=mock_table.audit_enabled,
        created_at=mock_table.created_at,
        updated_at=mock_table.updated_at,
    )
    refreshed_table.columns = []
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.delete_column.return_value = None
        mock_svc.get_table.return_value = refreshed_table
        mock_svc.get_index.return_value = set()
        MockService.return_value = mock_svc

        response = action_gateway_client.delete(
            f"/internal/tables/{mock_table.name}/columns/Score",
            params={"workspace_id": str(test_admin_role.workspace_id)},
        )

    assert response.status_code == status.HTTP_200_OK
    mock_svc.delete_column.assert_awaited_once_with(mock_table_column)


@pytest.mark.anyio
async def test_internal_delete_column_returns_refreshed_metadata(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    mock_table_column: TableColumn,
) -> None:
    refreshed_table = Table(
        id=mock_table.id,
        workspace_id=mock_table.workspace_id,
        name=mock_table.name,
        audit_enabled=mock_table.audit_enabled,
        created_at=mock_table.created_at,
        updated_at=mock_table.updated_at,
    )
    refreshed_table.columns = []
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table_by_name.return_value = mock_table
        mock_svc.delete_column.return_value = None
        mock_svc.get_table.return_value = refreshed_table
        mock_svc.get_index.return_value = set()
        MockService.return_value = mock_svc

        response = action_gateway_client.delete(
            f"/internal/tables/{mock_table.name}/columns/{mock_table_column.name}",
            params={"workspace_id": str(test_admin_role.workspace_id)},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "id": str(mock_table.id),
        "name": mock_table.name,
        "audit_enabled": True,
        "columns": [],
    }
    mock_svc.get_table.assert_awaited_once_with(
        mock_table.id,
        populate_existing=True,
    )


@pytest.mark.anyio
async def test_internal_lookup_table_error_returns_detail(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.lookup_rows.side_effect = RuntimeError(
            "database temporarily unavailable"
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/lookup",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"columns": ["score"], "values": [42], "limit": 1},
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["detail"] == "Table lookup failed"


@pytest.mark.anyio
async def test_internal_lookup_table_paginated_returns_cursor_page(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    expected_page = CursorPaginatedResponse(
        items=[{"id": str(uuid.uuid4()), "score": 42}],
        next_cursor="cursor-2",
        prev_cursor=None,
        has_more=True,
        has_previous=False,
    )
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.lookup_rows_page.return_value = expected_page
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/lookup",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={
                "columns": ["score"],
                "values": [42],
                "limit": 1,
                "cursor": "cursor-1",
                "paginate": True,
            },
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == expected_page.model_dump()
    mock_svc.lookup_rows_page.assert_awaited_once_with(
        mock_table.name,
        columns=["score"],
        values=[42],
        limit=1,
        cursor="cursor-1",
    )
    mock_svc.lookup_rows.assert_not_called()


@pytest.mark.anyio
async def test_internal_lookup_table_cursor_without_paginate_returns_items(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    expected_items = [{"id": str(uuid.uuid4()), "score": 42}]
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.lookup_rows_page.return_value = CursorPaginatedResponse(
            items=expected_items,
            next_cursor=None,
            prev_cursor="cursor-1",
            has_more=False,
            has_previous=True,
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/lookup",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={
                "columns": ["score"],
                "values": [42],
                "limit": 10,
                "cursor": "cursor-1",
            },
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == expected_items
    mock_svc.lookup_rows_page.assert_awaited_once()
    mock_svc.lookup_rows.assert_not_called()


@pytest.mark.anyio
async def test_internal_lookup_table_rejects_limit_above_cursor_max(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    response = action_gateway_client.post(
        f"/internal/tables/{mock_table.name}/lookup",
        params={"workspace_id": str(test_admin_role.workspace_id)},
        json={
            "columns": ["score"],
            "values": [42],
            "limit": config.TRACECAT__LIMIT_CURSOR_MAX + 1,
        },
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


@pytest.mark.anyio
async def test_internal_aggregate_rows_returns_serialized_response(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.aggregate_rows.return_value = AggregateResponse.model_validate(
            {
                "groups": [
                    {
                        "category": "alpha",
                        "numeric_key": Decimal("9007199254740992.1"),
                        "sum_amount": 3.5,
                    },
                    {
                        "category": "beta",
                        "numeric_key": Decimal("9007199254740992.2"),
                        "sum_amount": 4.5,
                    },
                ],
                "truncated": False,
            }
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/aggregate",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={
                "group_by": ["category"],
                "aggs": [{"function": "sum", "field": "amount"}],
            },
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "groups": [
            {
                "category": "alpha",
                "numeric_key": "9007199254740992.1",
                "sum_amount": 3.5,
            },
            {
                "category": "beta",
                "numeric_key": "9007199254740992.2",
                "sum_amount": 4.5,
            },
        ],
        "truncated": False,
    }
    mock_svc.aggregate_rows.assert_awaited_once()


@pytest.mark.anyio
async def test_internal_aggregate_rows_rejects_limit_above_maximum(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/aggregate",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"group_by": [], "limit": config.TRACECAT__LIMIT_AGG_GROUPS_MAX + 1},
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    MockService.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(
            TracecatValidationError("Unsupported aggregation"),
            status.HTTP_400_BAD_REQUEST,
            id="semantic-error",
        ),
        pytest.param(
            TracecatNotFoundError("Table not found"),
            status.HTTP_404_NOT_FOUND,
            id="missing-table",
        ),
        pytest.param(
            TracecatQueryTimeoutError(),
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            id="shared-timeout-contract",
        ),
        pytest.param(
            TracecatQueryOverflowError(),
            status.HTTP_400_BAD_REQUEST,
            id="shared-overflow-contract",
        ),
    ],
)
async def test_internal_aggregate_rows_maps_errors(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    error: Exception,
    expected_status: int,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.aggregate_rows.side_effect = error
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/aggregate",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"group_by": []},
        )

    assert response.status_code == expected_status


@pytest.mark.anyio
async def test_internal_aggregate_rows_sanitizes_unexpected_programming_error(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(internal_tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.aggregate_rows.side_effect = _programming_error(
            ValueError("sensitive database detail")
        )
        MockService.return_value = mock_svc

        response = action_gateway_client.post(
            f"/internal/tables/{mock_table.name}/aggregate",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"group_by": []},
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "sensitive database detail" not in response.text


@pytest.mark.anyio
async def test_empty_row_update_is_client_error(
    action_gateway_client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    error = TableRowError(
        "empty_update", "Row update must include at least one column."
    )
    with patch.object(internal_tables_router, "TablesService") as service_type:
        service = AsyncMock()
        service.get_table_by_name.return_value = mock_table
        service.update_row.side_effect = error
        service_type.return_value = service
        response = action_gateway_client.patch(
            f"/internal/tables/test_table/rows/{uuid.uuid4()}",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"data": {}},
        )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"detail": error.detail}
