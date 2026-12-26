"""HTTP-level tests for tables API endpoints."""

import uuid
from datetime import UTC, datetime
from types import ModuleType
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from asyncpg import DuplicateTableError
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tracecat.auth.types import Role
from tracecat.db.models import Table, TableColumn, TableFolder, Workspace
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import CursorPaginatedResponse
from tracecat.tables import internal_router as internal_tables_router
from tracecat.tables import router as tables_router
from tracecat.tables.enums import SqlType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.importer import CSVImporter


@pytest.fixture
def mock_table(test_workspace: Workspace) -> Table:
    """Create a mock table DB object."""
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


@pytest.mark.anyio
async def test_create_column_with_is_index_returns_indexed_column(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    column = TableColumn(
        id=uuid.UUID("eeeeeeee-eeee-4eee-eeee-eeeeeeeeeeef"),
        table_id=mock_table.id,
        name="email",
        type=SqlType.TEXT.value,
        nullable=False,
        default=None,
        options=None,
    )
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.return_value = mock_table
        mock_svc.create_column.return_value = column
        mock_svc.get_index.return_value = ["email"]
        MockService.return_value = mock_svc

        response = client.post(
            f"/tables/{mock_table.id}/columns",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={
                "name": "email",
                "type": SqlType.TEXT.value,
                "nullable": False,
                "is_index": True,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["id"] == str(column.id)
        assert data["is_index"] is True
        assert mock_svc.create_column.await_args is not None
        assert mock_svc.create_column.await_args.args[1].is_index is True


def _duplicate_table_error() -> ProgrammingError:
    duplicate_error = DuplicateTableError("Table already exists")
    programming_error = ProgrammingError("", {}, duplicate_error)
    programming_error.__cause__ = duplicate_error
    return programming_error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path", "payload", "service_method", "error", "status_code"),
    [
        pytest.param(
            "POST",
            "/tables",
            {
                "name": "duplicate_table",
                "description": "Duplicate table",
                "columns": [{"name": "id", "type": SqlType.TEXT.value}],
            },
            "create_table",
            _duplicate_table_error(),
            status.HTTP_409_CONFLICT,
            id="create-duplicate",
        ),
        pytest.param(
            "GET",
            f"/tables/{uuid.uuid4()}",
            None,
            "get_table",
            TracecatNotFoundError("Table not found"),
            status.HTTP_404_NOT_FOUND,
            id="get-not-found",
        ),
    ],
)
async def test_table_errors_map_to_http_status(
    client: TestClient,
    test_admin_role: Role,
    method: str,
    path: str,
    payload: dict[str, object] | None,
    service_method: str,
    error: Exception,
    status_code: int,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        getattr(mock_svc, service_method).side_effect = error
        MockService.return_value = mock_svc

        response = client.request(
            method,
            path,
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json=payload,
        )

    assert response.status_code == status_code


@pytest.mark.anyio
async def test_create_table_preserves_validation_details(
    client: TestClient,
    test_admin_role: Role,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.create_table.side_effect = TracecatValidationError(
            "Reserved name",
            detail={"code": "reserved_builtin_prefix", "prefix": "tc_"},
        )
        MockService.return_value = mock_svc

        response = client.post(
            "/tables",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "tc_reserved_table"},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == {
        "message": "Reserved name",
        "code": "reserved_builtin_prefix",
        "prefix": "tc_",
    }


@pytest.mark.anyio
async def test_update_table_preserves_validation_details(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.return_value = mock_table
        mock_svc.update_table.side_effect = TracecatValidationError(
            "Reserved name",
            detail={"code": "reserved_builtin_prefix", "prefix": "tc_"},
        )
        MockService.return_value = mock_svc

        response = client.patch(
            f"/tables/{mock_table.id}",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"name": "tc_reserved_table"},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == {
        "message": "Reserved name",
        "code": "reserved_builtin_prefix",
        "prefix": "tc_",
    }


_TABLE_SURFACE_PARAMS = [
    pytest.param(
        "client",
        tables_router,
        "/tables/ffffffff-ffff-4fff-ffff-ffffffffffff",
        "get_table",
        id="public",
    ),
    pytest.param(
        "action_gateway_client",
        internal_tables_router,
        "/internal/tables/test_table",
        "get_table_by_name",
        id="internal",
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("client_fixture", "router", "base_path", "get_table_method"),
    _TABLE_SURFACE_PARAMS,
)
@pytest.mark.parametrize(
    ("method", "suffix", "service_method", "message", "payload"),
    [
        pytest.param(
            "POST",
            "/rows",
            "insert_row",
            "Invalid numeric value: 'abc'",
            {"data": {"score": "abc"}},
            id="insert-invalid-numeric",
        ),
        pytest.param(
            "PATCH",
            f"/rows/{uuid.uuid4()}",
            "update_row",
            "Invalid integer value: '1.5'",
            {"data": {"attempts": "1.5"}},
            id="update-invalid-integer",
        ),
    ],
)
async def test_invalid_row_values_return_400(
    request: pytest.FixtureRequest,
    test_admin_role: Role,
    mock_table: Table,
    client_fixture: str,
    router: ModuleType,
    base_path: str,
    get_table_method: str,
    method: str,
    suffix: str,
    service_method: str,
    message: str,
    payload: dict[str, object],
) -> None:
    """Invalid row input should be surfaced as a client error."""
    http: TestClient = request.getfixturevalue(client_fixture)
    with patch.object(router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        getattr(mock_svc, get_table_method).return_value = mock_table
        getattr(mock_svc, service_method).side_effect = ValueError(message)
        MockService.return_value = mock_svc

        response = http.request(
            method,
            base_path + suffix,
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json=payload,
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("client_fixture", "router", "base_path", "get_table_method"),
    _TABLE_SURFACE_PARAMS,
)
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "error,expected_status",
    [
        (
            TableRowError(
                "missing_required_column",
                "Required column 'record_key' is missing.",
                column="record_key",
            ),
            400,
        ),
        (
            TableRowError(
                "null_not_allowed",
                "Column 'record_key' cannot be null.",
                column="record_key",
            ),
            400,
        ),
        (
            TableRowError(
                "unknown_column", "Column 'unknown' does not exist.", column="unknown"
            ),
            400,
        ),
        (
            TableRowError(
                "invalid_value",
                "Column 'attempts' requires a valid INTEGER value.",
                column="attempts",
            ),
            400,
        ),
        (
            TableRowError(
                "duplicate_value", "A value already exists in a unique column."
            ),
            409,
        ),
        (
            TableRowError(
                "write_conflict", "The write conflicted with a concurrent write."
            ),
            409,
        ),
    ],
)
async def test_row_errors_have_structured_client_responses(
    request: pytest.FixtureRequest,
    test_admin_role: Role,
    mock_table: Table,
    client_fixture: str,
    router: ModuleType,
    base_path: str,
    get_table_method: str,
    batch: bool,
    error: TableRowError,
    expected_status: int,
) -> None:
    http: TestClient = request.getfixturevalue(client_fixture)
    with patch.object(router, "TablesService") as service_type:
        service = AsyncMock()
        getattr(service, get_table_method).return_value = mock_table
        service.insert_row.side_effect = error
        service.batch_insert_rows.side_effect = error
        service_type.return_value = service
        payload = {"rows": [{}]} if batch else {"data": {}}
        response = http.post(
            f"{base_path}/rows" + ("/batch" if batch else ""),
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json=payload,
        )
    assert response.status_code == expected_status
    assert response.json() == {"detail": error.detail}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("client_fixture", "router", "base_path", "get_table_method"),
    _TABLE_SURFACE_PARAMS,
)
@pytest.mark.parametrize("batch", [False, True])
async def test_unrecognized_row_database_errors_remain_server_errors(
    request: pytest.FixtureRequest,
    test_admin_role: Role,
    mock_table: Table,
    client_fixture: str,
    router: ModuleType,
    base_path: str,
    get_table_method: str,
    batch: bool,
) -> None:
    http: TestClient = request.getfixturevalue(client_fixture)
    with patch.object(router, "TablesService") as service_type:
        service = AsyncMock()
        getattr(service, get_table_method).return_value = mock_table
        error = IntegrityError(
            "private SQL",
            {"value": "private-test-value"},
            RuntimeError("unknown failure"),
        )
        service.insert_row.side_effect = error
        service.batch_insert_rows.side_effect = error
        service_type.return_value = service
        response = TestClient(http.app, raise_server_exceptions=False).post(
            f"{base_path}/rows" + ("/batch" if batch else ""),
            params={"workspace_id": str(test_admin_role.workspace_id)},
            json={"rows": [{}]} if batch else {"data": {}},
        )
    assert response.status_code == 500
    assert "private SQL" not in response.text
    assert "private-test-value" not in response.text


@pytest.mark.anyio
async def test_list_table_rows_passes_search_and_sort_params(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.return_value = mock_table
        mock_svc.list_rows.return_value = CursorPaginatedResponse(items=[])
        MockService.return_value = mock_svc

        response = client.get(
            f"/tables/{mock_table.id}/rows",
            params={
                "workspace_id": str(test_admin_role.workspace_id),
                "search_term": "alpha",
                "search_column": "name",
                "order_by": "name",
                "sort": "asc",
            },
        )

    assert response.status_code == status.HTTP_200_OK
    kwargs = mock_svc.list_rows.await_args.kwargs
    assert kwargs == {
        "search_term": "alpha",
        "search_column": "name",
        "order_by": "name",
        "sort": "asc",
    }


@pytest.mark.anyio
async def test_list_table_rows_invalid_search_column_returns_400(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.return_value = mock_table
        mock_svc.list_rows.side_effect = ValueError("Invalid search_column: missing")
        MockService.return_value = mock_svc

        response = client.get(
            f"/tables/{mock_table.id}/rows",
            params={
                "workspace_id": str(test_admin_role.workspace_id),
                "search_term": "alpha",
                "search_column": "missing",
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Invalid search_column: missing"


@pytest.mark.anyio
async def test_list_table_rows_overlong_search_term_returns_422(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        MockService.return_value = mock_svc

        response = client.get(
            f"/tables/{mock_table.id}/rows",
            params={
                "workspace_id": str(test_admin_role.workspace_id),
                "search_term": "a" * 1001,
                "search_column": "name",
            },
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    mock_svc.list_rows.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("folder_path", "expect_lookup"),
    [
        pytest.param("/imports/", True, id="folder"),
        pytest.param("/", False, id="root-slash"),
        pytest.param(None, False, id="root-omitted"),
    ],
)
async def test_import_table_from_csv_resolves_folder_path(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    folder_path: str | None,
    expect_lookup: bool,
) -> None:
    folder = TableFolder(
        id=uuid.uuid4(),
        workspace_id=mock_table.workspace_id,
        name="imports",
        path="/imports/",
    )
    with (
        patch.object(tables_router, "TablesService") as MockService,
        patch.object(tables_router, "TableFolderService") as MockFolderService,
    ):
        mock_svc = AsyncMock()
        mock_svc.import_table_from_csv.return_value = (mock_table, 1, [])
        mock_svc.get_table.return_value = mock_table
        mock_svc.get_index.return_value = []
        MockService.return_value = mock_svc
        mock_folder_svc = AsyncMock()
        mock_folder_svc.get_folder_by_path.return_value = folder
        MockFolderService.return_value = mock_folder_svc

        data = {} if folder_path is None else {"folder_path": folder_path}
        response = client.post(
            "/tables/import",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            files={"file": ("events.csv", b"name\nalpha\n", "text/csv")},
            data=data,
        )

    assert response.status_code == status.HTTP_201_CREATED
    call = mock_svc.import_table_from_csv.await_args
    assert call is not None
    if expect_lookup:
        mock_folder_svc.get_folder_by_path.assert_awaited_once_with("/imports/")
        assert call.kwargs["folder_id"] == folder.id
    else:
        mock_folder_svc.get_folder_by_path.assert_not_awaited()
        assert call.kwargs["folder_id"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(
            TableRowError("write_conflict", "The write conflicted."),
            status.HTTP_409_CONFLICT,
            id="write_conflict",
        ),
        pytest.param(
            TableRowError("invalid_value", "Bad value.", column="name"),
            status.HTTP_400_BAD_REQUEST,
            id="invalid_value",
        ),
    ],
)
async def test_csv_import_error_reports_rows_already_imported(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
    error: TableRowError,
    expected_status: int,
) -> None:
    """Earlier chunks commit, so a later row error must say what was saved."""
    mock_table.columns = [
        TableColumn(
            id=uuid.UUID("eeeeeeee-eeee-4eee-eeee-eeeeeeeeeee1"),
            table_id=mock_table.id,
            name="name",
            type=SqlType.TEXT.value,
            nullable=True,
            default=None,
        )
    ]
    chunk = CSVImporter([]).chunk_size
    rows = "".join(f"row{n}\n" for n in range(chunk + 1))
    with patch.object(tables_router, "TablesService") as service_type:
        service = AsyncMock()
        service.get_table.return_value = mock_table
        service.batch_insert_rows.side_effect = [chunk, error]
        service_type.return_value = service
        response = client.post(
            f"/tables/{mock_table.id}/import",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            files={"file": ("rows.csv", f"name\n{rows}".encode(), "text/csv")},
            data={"column_mapping": orjson.dumps({"name": "name"}).decode()},
        )

    assert response.status_code == expected_status
    assert response.json()["detail"] == {
        "code": error.code,
        "column": error.detail["column"],
        "message": f"{chunk} rows were imported before this error. "
        f"{error.detail['message']} Import only the remaining rows.",
    }


@pytest.mark.anyio
async def test_import_table_from_csv_unknown_folder_returns_404(
    client: TestClient,
    test_admin_role: Role,
) -> None:
    with (
        patch.object(tables_router, "TablesService") as MockService,
        patch.object(tables_router, "TableFolderService") as MockFolderService,
    ):
        mock_svc = AsyncMock()
        MockService.return_value = mock_svc
        mock_folder_svc = AsyncMock()
        mock_folder_svc.get_folder_by_path.return_value = None
        MockFolderService.return_value = mock_folder_svc

        response = client.post(
            "/tables/import",
            params={"workspace_id": str(test_admin_role.workspace_id)},
            files={"file": ("events.csv", b"name\nalpha\n", "text/csv")},
            data={"folder_path": "/missing/"},
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["detail"] == "Folder with path '/missing/' not found"
    mock_svc.import_table_from_csv.assert_not_awaited()


@pytest.mark.anyio
async def test_get_table_csv_streams_attachment(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    async def iter_rows_csv(_table: Table):
        yield "city\r\n"
        yield "NYC\r\n"

    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.return_value = mock_table
        mock_svc.iter_rows_csv = iter_rows_csv
        MockService.return_value = mock_svc

        response = client.get(
            f"/tables/{mock_table.id}/csv",
            params={"workspace_id": str(test_admin_role.workspace_id)},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.headers["content-type"].startswith("text/csv")
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="test_table.csv"'
    )
    assert response.text == "city\r\nNYC\r\n"


@pytest.mark.anyio
async def test_get_table_csv_unknown_table_returns_404(
    client: TestClient,
    test_admin_role: Role,
    mock_table: Table,
) -> None:
    with patch.object(tables_router, "TablesService") as MockService:
        mock_svc = AsyncMock()
        mock_svc.get_table.side_effect = TracecatNotFoundError("Table not found")
        MockService.return_value = mock_svc

        response = client.get(
            f"/tables/{mock_table.id}/csv",
            params={"workspace_id": str(test_admin_role.workspace_id)},
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
