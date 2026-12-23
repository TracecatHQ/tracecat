from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException, status
from fastapi.datastructures import UploadFile
from starlette.datastructures import Headers

from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.tables.router import _read_csv_upload_with_limit, list_tables


@pytest.mark.anyio
async def test_read_csv_upload_with_limit_allows_within_limit():
    content = b"column_a,column_b\nvalue1,value2\n"
    upload = UploadFile(
        filename="test.csv",
        file=BytesIO(content),
        headers=Headers({"content-type": "text/csv"}),
    )

    result = await _read_csv_upload_with_limit(upload, max_size=len(content) + 10)

    assert result == content


@pytest.mark.anyio
async def test_read_csv_upload_with_limit_rejects_oversized_file():
    limit = 10
    content = b"x" * (limit + 1)
    upload = UploadFile(
        filename="large.csv",
        file=BytesIO(content),
        headers=Headers({"content-type": "text/csv"}),
    )

    with pytest.raises(HTTPException) as exc:
        await _read_csv_upload_with_limit(upload, max_size=limit)

    assert exc.value.status_code == status.HTTP_413_CONTENT_TOO_LARGE


@pytest.mark.anyio
async def test_read_csv_upload_with_limit_rejects_empty_file():
    upload = UploadFile(
        filename="empty.csv",
        file=BytesIO(b""),
        headers=Headers({"content-type": "text/csv"}),
    )

    with pytest.raises(HTTPException) as exc:
        await _read_csv_upload_with_limit(upload, max_size=10)

    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.anyio
async def test_list_tables_includes_column_count():
    now = datetime.now(UTC)
    table_id = uuid4()
    empty_table_id = uuid4()
    fake_tables = [
        SimpleNamespace(
            id=table_id,
            name="indicators",
            folder_id=None,
            columns=[object(), object(), object()],
            created_at=now,
            updated_at=now,
        ),
        SimpleNamespace(
            id=empty_table_id,
            name="empty_table",
            folder_id=None,
            columns=[],
            created_at=now,
            updated_at=now,
        ),
    ]
    role = Role(
        type="user",
        organization_id=uuid4(),
        workspace_id=uuid4(),
        user_id=uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"table:read"}),
    )
    session = AsyncMock()
    token = ctx_role.set(role)
    try:
        with patch("tracecat.tables.router.TablesService") as service_cls:
            service_cls.return_value.list_tables = AsyncMock(return_value=fake_tables)
            result = await list_tables(role=role, session=session)
    finally:
        ctx_role.reset(token)

    assert len(result) == 2
    assert result[0].id == table_id
    assert result[0].name == "indicators"
    assert result[0].column_count == 3
    assert result[1].id == empty_table_id
    assert result[1].column_count == 0
