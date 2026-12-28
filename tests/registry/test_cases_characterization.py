"""Characterization tests for core.cases UDFs.

These tests verify the behavior of case UDFs as black boxes, using real database
operations. They serve as regression tests for the SDK migration - the same tests
should pass before and after migration.

Test Strategy:
- No mocks - tests exercise the full path through the service layer
- Tests assert on inputs → outputs of UDFs
- Implementation details (direct service calls vs SDK) are abstracted away
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, cast, get_args

import httpx
import orjson
import pytest
import sqlalchemy as sa
from httpx import ASGITransport
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry import types
from tracecat_registry.context import RegistryContext, clear_context, set_context
from tracecat_registry.core.cases import (
    PriorityType,
    add_case_tag,
    aggregate_cases,
    assign_user,
    assign_user_by_email,
    create_case,
    create_comment,
    delete_attachment,
    delete_case,
    download_attachment,
    get_attachment,
    get_attachment_download_url,
    get_case,
    get_comment_thread,
    list_attachments,
    list_case_events,
    list_cases,
    list_comment_threads,
    list_comments,
    remove_case_tag,
    reply_to_comment,
    search_cases,
    update_case,
    update_comment,
    upload_attachment,
)
from tracecat_registry.core.ee.durations import get_case_metrics
from tracecat_registry.core.tasks import create_task, list_tasks
from tracecat_registry.sdk.exceptions import (
    TracecatNotFoundError as SDKNotFoundError,
)
from tracecat_registry.sdk.exceptions import (
    TracecatValidationError as SDKValidationError,
)

from tests.conftest import _minio_credentials
from tests.shared import add_workspace_member
from tracecat import config
from tracecat.auth.dependencies import (
    ExecutorWorkspaceRole,
    OrgUserRole,
    ServiceRole,
    WorkspaceActorRouteRole,
    WorkspaceUserRole,
)
from tracecat.auth.executor_tokens import mint_executor_token
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.durations.schemas import (
    CaseDurationDefinitionCreate,
    CaseDurationEventAnchor,
)
from tracecat.cases.durations.service import CaseDurationDefinitionService
from tracecat.cases.enums import (
    CaseEventType,
    CaseFieldKind,
    CasePriority,
    CaseSeverity,
)
from tracecat.cases.router import cases_router
from tracecat.cases.schemas import CaseFieldCreate
from tracecat.cases.service import CaseFieldsService
from tracecat.contexts import ctx_role
from tracecat.db.dependencies import get_async_session
from tracecat.db.models import Case, User, Workspace
from tracecat.executor.action_gateway.app import create_app as create_action_gateway_app
from tracecat.registry.repository import Repository
from tracecat.tables.enums import SqlType
from tracecat.validation.common import json_schema_to_pydantic

# Advisory lock ID for serializing case_fields schema creation in tests.
# This prevents deadlocks when concurrent tests create workspace-scoped tables
# with FK constraints to the same parent table.
_CASE_FIELDS_SCHEMA_LOCK_ID = 0x7472616365636174  # "tracecat" in hex
_ACTION_GATEWAY_SOCKET = "/tmp/tracecat-test-action-gateway.sock"
app = create_action_gateway_app()
# Exercise public and internal case routes with the same real test database.
app.include_router(cases_router)


def _case_items(
    result: list[types.CaseReadMinimal] | types.CaseListResponse,
) -> list[types.CaseReadMinimal]:
    """Normalize list/search case UDF outputs to case items."""
    if isinstance(result, list):
        return result
    return result["items"]


@pytest.fixture
async def cases_test_role(svc_workspace: Workspace) -> Role:
    """Create a service role for case UDF tests."""
    return Role(
        type="service",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-runner",
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-runner"],
    )


@pytest.fixture
async def cases_ctx(
    cases_test_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Set up the ctx_role and registry context for case UDF tests.

    Also pre-initializes the case_fields workspace schema with an advisory lock
    to prevent deadlocks when multiple tests run concurrently. The deadlock occurs
    because CREATE TABLE with FK constraints acquires ShareRowExclusiveLock on
    the referenced table, and concurrent schema creations can deadlock.

    Routes SDK calls through the Action Gateway ASGI app.
    """
    monkeypatch.setattr(config, "TRACECAT__DB_ENCRYPTION_KEY", "enabled")

    # Acquire advisory lock to serialize schema creation across concurrent tests
    await session.execute(
        sa.text(f"SELECT pg_advisory_xact_lock({_CASE_FIELDS_SCHEMA_LOCK_ID})")
    )

    # Pre-initialize the case_fields schema while holding the lock
    fields_service = CaseFieldsService(session=session, role=cases_test_role)
    await fields_service.initialize_workspace_schema()
    await session.commit()

    # Set up registry context for SDK access within UDFs
    workflow_id = "test-workflow-id"
    wf_exec_id = "test-wf-exec-id"
    assert cases_test_role.workspace_id is not None
    executor_token = mint_executor_token(
        workspace_id=cases_test_role.workspace_id,
        user_id=cases_test_role.user_id,
        wf_id=workflow_id,
        wf_exec_id=wf_exec_id,
    )
    registry_ctx = RegistryContext(
        workspace_id=str(cases_test_role.workspace_id),
        workflow_id=workflow_id,
        run_id="test-run-id",
        wf_exec_id=wf_exec_id,
        environment="default",
        token=executor_token,
    )
    set_context(registry_ctx)
    monkeypatch.setenv("TRACECAT__ACTION_GATEWAY_SOCKET", _ACTION_GATEWAY_SOCKET)

    def create_gateway_transport(*, uds: str) -> ASGITransport:
        assert uds == _ACTION_GATEWAY_SOCKET
        return ASGITransport(app=app)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", create_gateway_transport)

    # Override role dependencies to use our test role
    def override_role():
        return cases_test_role

    role_dependencies = [
        ExecutorWorkspaceRole,
        WorkspaceUserRole,
        WorkspaceActorRouteRole,
        ServiceRole,
        OrgUserRole,
    ]
    for annotated_type in role_dependencies:
        metadata = get_args(annotated_type)
        # metadata[0] is Role, metadata[1] is the Depends(...) object
        if len(metadata) > 1 and hasattr(metadata[1], "dependency"):
            app.dependency_overrides[metadata[1].dependency] = override_role

    # Also need to override the DB session to use the test session
    async def override_get_async_session():
        yield session

    app.dependency_overrides[get_async_session] = override_get_async_session

    token = ctx_role.set(cases_test_role)
    try:
        yield cases_test_role
    finally:
        ctx_role.reset(token)
        clear_context()
        app.dependency_overrides.clear()


@pytest.mark.anyio
@pytest.mark.dbtest
@pytest.mark.usefixtures("db", "cases_ctx")
class TestAggregateCases:
    async def test_url_custom_fields_use_url_text_not_json_or_label(
        self, session: AsyncSession, cases_ctx: Role
    ) -> None:
        fields = CaseFieldsService(session=session, role=cases_ctx)
        await fields.create_field(
            CaseFieldCreate(name="link", type=SqlType.JSONB, kind=CaseFieldKind.URL)
        )
        await fields.create_field(CaseFieldCreate(name="raw", type=SqlType.JSONB))
        for path, label in [
            ("first", "First label"),
            ("first", "Other label"),
            ("other", "First label"),
        ]:
            await create_case(
                summary="Synthetic URL aggregation case",
                description="",
                fields={"link": {"url": f"https://example.com/{path}", "label": label}},
            )

        assert await aggregate_cases(
            group_by=["fields.link"],
            filters={
                "field": "fields.link",
                "op": "eq",
                "value": "https://example.com/first",
            },
        ) == {
            "groups": [{"fields.link": "https://example.com/first", "count": 2}],
            "truncated": False,
        }
        with pytest.raises(SDKValidationError) as unsupported:
            await aggregate_cases(group_by=["fields.raw"])
        assert unsupported.value.status_code == 400

    async def test_registered_action_groups_custom_fields(
        self, session: AsyncSession, cases_ctx: Role
    ) -> None:
        fields = CaseFieldsService(session=session, role=cases_ctx)
        for name, field_type in [("region", SqlType.TEXT), ("amount", SqlType.NUMERIC)]:
            await fields.create_field(CaseFieldCreate(name=name, type=field_type))
        for region, amount, severity in [
            ("alpha", 10, "high"),
            ("alpha", 20, "fatal"),
            ("beta", 5, "low"),
            (None, 15, "critical"),
        ]:
            await create_case(
                summary="Synthetic aggregation case",
                description="Synthetic description",
                severity=severity,  # ty: ignore[invalid-argument-type]
                fields={"region": region, "amount": amount},
            )

        repo = Repository()
        repo._register_udf_from_function(aggregate_cases, name="aggregate_cases")
        action = repo.get("core.cases.aggregate_cases")
        model = json_schema_to_pydantic(action.get_interface()["expects"])
        args = model.model_validate(
            {
                "group_by": [{"field": "fields.region", "alias": "region"}],
                "filters": {
                    "and": [
                        {"field": "severity", "op": "gte", "value": "high"},
                        {"not": {"field": "fields.amount", "op": "lt", "value": 10}},
                    ]
                },
                "aggs": [
                    {"function": "count"},
                    {"function": "sum", "field": "fields.amount", "alias": "total"},
                ],
                "order_by": "total",
                "sort": "desc",
            }
        )
        result = await action.fn(**action.validate_args(args.model_dump()))
        assert result == {
            "groups": [
                {"region": "alpha", "count": 2, "total": 30.0},
                {"region": None, "count": 1, "total": 15.0},
            ],
            "truncated": False,
        }
        assert isinstance(result["groups"][0]["total"], float)
        TypeAdapter(types.AggregateResponse).validate_python(result)
        assert await aggregate_cases(group_by=[]) == {
            "groups": [{"count": 4}],
            "truncated": False,
        }
        assert await aggregate_cases(
            group_by=["fields.region"], min_count=2, limit=1
        ) == {"groups": [{"fields.region": "alpha", "count": 2}], "truncated": False}
        assert await aggregate_cases(group_by=["fields.region"], limit=1) == {
            "groups": [{"fields.region": "alpha", "count": 2}],
            "truncated": True,
        }
        assert await aggregate_cases(
            group_by=["fields.region"],
            filters={"field": "fields.region", "op": "is_null"},
        ) == {"groups": [{"fields.region": None, "count": 1}], "truncated": False}
        time_args = model.model_validate(
            {
                "group_by": [
                    {"field": "created_at", "bucket": "month", "timezone": "UTC"}
                ]
            }
        )
        time_result = await action.fn(**action.validate_args(time_args.model_dump()))
        assert sum(group["count"] for group in time_result["groups"]) == 4
        assert all(group["created_at"].endswith("Z") for group in time_result["groups"])

    async def test_omitted_limit_uses_server_default(self) -> None:
        """Also runs in fresh processes with lower and higher configured limits."""
        priorities: list[PriorityType] = ["low", "medium", "high"]
        for priority in priorities:
            await create_case(
                summary="Synthetic aggregation case", description="", priority=priority
            )
        result = await aggregate_cases(
            group_by=["priority"], order_by="priority", sort="asc"
        )
        expected_count = min(config.TRACECAT__LIMIT_AGG_GROUPS_DEFAULT, 3)
        assert result == {
            "groups": [
                {"priority": priority, "count": 1}
                for priority in ["low", "medium", "high"][:expected_count]
            ],
            "truncated": expected_count < 3,
        }
        assert await aggregate_cases(
            group_by=[], limit=config.TRACECAT__LIMIT_AGG_GROUPS_MAX
        ) == {"groups": [{"count": 3}], "truncated": False}
        with pytest.raises(SDKValidationError) as exc:
            await aggregate_cases(
                group_by=[], limit=config.TRACECAT__LIMIT_AGG_GROUPS_MAX + 1
            )
        assert exc.value.status_code == 422

    async def test_invalid_requests_preserve_status(self) -> None:
        assert await aggregate_cases(group_by=[]) == {
            "groups": [{"count": 0}],
            "truncated": False,
        }
        with pytest.raises(SDKValidationError) as semantic:
            await aggregate_cases(group_by=["fields.missing"])
        assert semantic.value.status_code == 400
        for invalid in [{"aggs": []}, {"limit": 0}]:
            with pytest.raises(SDKValidationError) as structural:
                await aggregate_cases(group_by=[], **invalid)  # ty: ignore[invalid-argument-type]
            assert structural.value.status_code == 422

    async def test_missing_custom_field_row_shares_null_group(
        self, session: AsyncSession, cases_ctx: Role
    ) -> None:
        fields = CaseFieldsService(session=session, role=cases_ctx)
        await fields.create_field(CaseFieldCreate(name="region", type=SqlType.TEXT))
        await create_case(
            summary="Explicit null", description="", fields={"region": None}
        )
        # Older cases can lack the row that current case creation always adds.
        session.add(
            Case(
                workspace_id=cases_ctx.workspace_id,
                summary="Missing fields",
                description="",
                priority=CasePriority.UNKNOWN,
                severity=CaseSeverity.UNKNOWN,
            )
        )
        await session.flush()
        expected = {"groups": [{"fields.region": None, "count": 2}], "truncated": False}
        assert await aggregate_cases(group_by=["fields.region"]) == expected
        assert (
            await aggregate_cases(
                group_by=["fields.region"],
                filters={"field": "fields.region", "op": "is_null"},
            )
            == expected
        )

    async def test_real_timeout_preserves_error_details(
        self, session: AsyncSession, cases_ctx: Role, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await create_case(summary="Synthetic timeout case", description="")
        fields = CaseFieldsService(session=session, role=cases_ctx)
        await fields.create_field(CaseFieldCreate(name="slow", type=SqlType.INTEGER))
        connection = await session.connection()
        # Only this test workspace's generated schema is affected. A real slow
        # view makes the timeout deterministic without mocking query execution.
        schema = connection.dialect.identifier_preparer.quote_schema(fields.schema_name)
        await session.execute(sa.text(f"DROP TABLE {schema}.case_fields"))
        await session.execute(
            sa.text(
                f"CREATE VIEW {schema}.case_fields AS "
                "SELECT id AS case_id, 1 AS slow FROM public.case CROSS JOIN pg_sleep(0.05)"
            )
        )
        monkeypatch.setattr(config, "TRACECAT__AGG_STATEMENT_TIMEOUT_MS", 1)
        with pytest.raises(SDKValidationError) as exc:
            await aggregate_cases(group_by=["fields.slow"])
        assert exc.value.status_code == 422
        assert isinstance(exc.value.detail, dict)
        assert exc.value.detail["code"] == "query_timeout"
        monkeypatch.setattr(config, "TRACECAT__AGG_STATEMENT_TIMEOUT_MS", 30_000)
        assert await aggregate_cases(group_by=[]) == {
            "groups": [{"count": 1}],
            "truncated": False,
        }


@pytest.mark.dbtest
@pytest.mark.slow
@pytest.mark.parametrize(("default", "maximum"), [(2, 50), (1200, 2000)])
def test_aggregate_cases_server_limit_overrides(
    default: int, maximum: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Load deployment settings before request models and FastAPI cache them.
    # Each process uses its own randomly named database (tests.database).
    # Parent test selection must not deselect the explicitly requested child test.
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k server_limit_overrides -m slow")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/registry/test_cases_characterization.py::TestAggregateCases::test_omitted_limit_uses_server_default",
            "-o",
            "addopts=",
            "-n",
            "0",
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "PYTEST_ADDOPTS": "",
            "TRACECAT__LIMIT_AGG_GROUPS_DEFAULT": str(default),
            "TRACECAT__LIMIT_AGG_GROUPS_MAX": str(maximum),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def blob_storage_config(monkeypatch: pytest.MonkeyPatch):
    """Configure blob storage to use local MinIO for attachment tests.

    The dev stack exposes MinIO at localhost:9000. We need to override the
    config module values to point to this endpoint.
    """
    # Set environment variables for blob storage
    access_key, secret_key = _minio_credentials()
    monkeypatch.setenv("TRACECAT__BLOB_STORAGE_ENDPOINT", "http://localhost:9000")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", access_key)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", secret_key)

    # Also update the config module's values directly since they're already loaded
    monkeypatch.setattr(
        config, "TRACECAT__BLOB_STORAGE_ENDPOINT", "http://localhost:9000"
    )

    yield


@pytest.fixture
async def test_user(
    db,  # noqa: ARG001
    session: AsyncSession,
    svc_workspace: Workspace,
    cases_ctx: Role,  # noqa: ARG001
) -> User:
    """Create a workspace member for assign_user tests.

    Uses the test session which is shared with the API via dependency override.

    IMPORTANT: This fixture must depend on cases_ctx to ensure the session override
    is in place before the user is created.
    """
    user_id = uuid.uuid4()
    user_email = f"test-user-{uuid.uuid4().hex[:8]}@example.com"

    # Use the test session which is shared with the API
    user = User(
        id=user_id,
        email=user_email,
        hashed_password="hashed",
        first_name="Test",
        last_name="User",
    )
    session.add(user)
    await session.flush()
    await add_workspace_member(
        session,
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        user_id=user.id,
    )
    return user


# =============================================================================
# create_case characterization tests
# =============================================================================


@pytest.mark.anyio
class TestCreateCase:
    """Characterization tests for create_case UDF."""

    async def test_create_case_basic(self, db, session: AsyncSession, cases_ctx: Role):
        """Create a case with basic required fields."""
        result = await create_case(
            summary="Test Security Alert",
            description="A test security alert for characterization testing.",
        )

        # Validate against SDK type
        TypeAdapter(types.Case).validate_python(result)

        assert result["summary"] == "Test Security Alert"
        assert (
            result["description"]
            == "A test security alert for characterization testing."
        )
        assert "id" in result
        assert "created_at" in result
        assert "updated_at" in result
        assert result["status"] == "unknown"
        assert result["priority"] == "unknown"
        assert result["severity"] == "unknown"

    async def test_create_case_with_all_fields(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create a case with all optional fields."""
        result = await create_case(
            summary="Critical Security Incident",
            description="A critical security incident requiring immediate attention.",
            priority="critical",
            severity="high",
            status="new",
            payload={"source": "test", "data": [1, 2, 3]},
        )

        assert result["summary"] == "Critical Security Incident"
        assert result["priority"] == "critical"
        assert result["severity"] == "high"
        assert result["status"] == "new"
        assert result["payload"] == {"source": "test", "data": [1, 2, 3]}

    async def test_create_case_with_tags(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create a case with tags."""
        # First create a tag to use
        tag_name = f"create-case-tag-{uuid.uuid4().hex[:8]}"
        case_for_tag = await create_case(
            summary="Temp Case",
            description="Temporary case to create tag",
        )
        await add_case_tag(
            case_id=str(case_for_tag["id"]),
            tag=tag_name,
            create_if_missing=True,
        )

        # Now create a case with the tag
        result = await create_case(
            summary="Case with Tags",
            description="Test case with tags.",
            tags=[tag_name],
        )

        assert result["summary"] == "Case with Tags"
        assert "id" in result

    async def test_create_case_with_tags_create_if_missing(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create a case with tags using create_missing_tags to auto-create tags."""
        tag_name = f"auto-create-tag-{uuid.uuid4().hex[:8]}"

        result = await create_case(
            summary="Case with Auto Tags",
            description="Test case with auto-created tags.",
            tags=[tag_name],
            create_missing_tags=True,
        )

        assert result["summary"] == "Case with Auto Tags"
        assert "id" in result

        # Verify the tag was created and attached
        full_case = await get_case(case_id=str(result["id"]))
        tag_refs = [t["ref"] for t in full_case["tags"]]
        assert tag_name in tag_refs

    async def test_create_case_with_unknown_tag_creates_no_case(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """An unknown tag fails the create and leaves no case behind."""
        summary = f"Unknown tag case {uuid.uuid4().hex[:8]}"

        with pytest.raises(SDKValidationError) as exc:
            await create_case(
                summary=summary,
                description="Test case with an unknown tag.",
                tags=[f"missing-tag-{uuid.uuid4().hex[:8]}"],
            )

        assert exc.value.status_code == 400
        summaries = [case["summary"] for case in _case_items(await list_cases())]
        assert summary not in summaries


# =============================================================================
# get_case characterization tests
# =============================================================================


@pytest.mark.anyio
class TestGetCase:
    """Characterization tests for get_case UDF."""

    async def test_get_case_returns_case_details(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Get case returns full case details."""
        created = await create_case(
            summary="Test Case",
            description="Test description",
            priority="medium",
        )

        result = await get_case(case_id=str(created["id"]))

        # Validate against SDK type
        TypeAdapter(types.CaseRead).validate_python(result)

        assert str(result["id"]) == str(created["id"])
        assert result["summary"] == "Test Case"
        assert result["description"] == "Test description"
        assert result["priority"] == "medium"
        assert "fields" in result  # get_case includes field definitions

    async def test_get_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Get case with invalid ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await get_case(case_id=fake_id)


# =============================================================================
# update_case characterization tests
# =============================================================================


@pytest.mark.anyio
class TestUpdateCase:
    """Characterization tests for update_case UDF."""

    async def test_update_case_modifies_fields(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case modifies specified fields."""
        created = await create_case(
            summary="Original Summary",
            description="Original description",
            priority="low",
        )

        result = await update_case(
            case_id=str(created["id"]),
            summary="Updated Summary",
            priority="high",
        )

        # Validate against SDK type
        TypeAdapter(types.Case).validate_python(result)

        assert result["summary"] == "Updated Summary"
        assert result["priority"] == "high"
        assert result["description"] == "Original description"  # Unchanged

    async def test_update_case_append_description(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case with append=True appends to description."""
        created = await create_case(
            summary="Test Case",
            description="Initial description.",
        )

        result = await update_case(
            case_id=str(created["id"]),
            description="Additional notes.",
            append=True,
        )

        assert "Initial description." in result["description"]
        assert "Additional notes." in result["description"]

    async def test_update_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case with invalid ID raises ValueError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await update_case(case_id=fake_id, summary="New Summary")

    async def test_update_case_severity_and_status(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case modifies severity and status."""
        created = await create_case(
            summary="Test Case",
            description="Test description",
            severity="low",
            status="new",
        )

        result = await update_case(
            case_id=str(created["id"]),
            severity="critical",
            status="in_progress",
        )

        assert result["severity"] == "critical"
        assert result["status"] == "in_progress"

    async def test_update_case_payload(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case modifies payload."""
        created = await create_case(
            summary="Test Case",
            description="Test description",
            payload={"original": "data"},
        )

        result = await update_case(
            case_id=str(created["id"]),
            payload={"updated": "payload", "new_field": 123},
        )

        assert result["payload"] == {"updated": "payload", "new_field": 123}

    async def test_update_case_tags(self, db, session: AsyncSession, cases_ctx: Role):
        """Update case replaces all tags."""
        created = await create_case(
            summary="Test Case for Tags",
            description="Test description",
        )

        # Add initial tag
        tag1_name = f"tag1-{uuid.uuid4().hex[:8]}"
        await add_case_tag(
            case_id=str(created["id"]),
            tag=tag1_name,
            create_if_missing=True,
        )

        # Create another tag and update case to replace tags
        tag2_name = f"tag2-{uuid.uuid4().hex[:8]}"
        case_for_tag = await create_case(
            summary="Temp",
            description="Temp",
        )
        await add_case_tag(
            case_id=str(case_for_tag["id"]),
            tag=tag2_name,
            create_if_missing=True,
        )

        result = await update_case(
            case_id=str(created["id"]),
            tags=[tag2_name],
        )

        assert "id" in result

    async def test_update_case_tags_create_if_missing(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update case tags using create_missing_tags to auto-create tags."""
        created = await create_case(
            summary="Test Case for Auto Tags",
            description="Test description",
        )

        tag_name = f"auto-update-tag-{uuid.uuid4().hex[:8]}"

        result = await update_case(
            case_id=str(created["id"]),
            tags=[tag_name],
            create_missing_tags=True,
        )

        assert "id" in result

        # Verify the tag was created and attached
        full_case = await get_case(case_id=str(result["id"]))
        tag_refs = [t["ref"] for t in full_case["tags"]]
        assert tag_name in tag_refs


# =============================================================================
# list_cases characterization tests
# =============================================================================


@pytest.mark.anyio
class TestListCases:
    """Characterization tests for list_cases UDF."""

    async def test_list_cases_returns_created_cases(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List cases returns cases created in the workspace."""
        await create_case(summary="Case 1", description="Description 1")
        await create_case(summary="Case 2", description="Description 2")

        result = _case_items(await list_cases())

        TypeAdapter(list[types.CaseReadMinimal]).validate_python(result)
        assert len(result) >= 2
        summaries = [c["summary"] for c in result]
        assert "Case 1" in summaries
        assert "Case 2" in summaries

    async def test_list_cases_respects_limit(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List cases respects the limit parameter."""
        for i in range(5):
            await create_case(summary=f"Case {i}", description=f"Description {i}")

        result = _case_items(await list_cases(limit=3))

        assert len(result) == 3

    async def test_list_cases_with_order_by_and_sort(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List cases respects order_by and sort parameters."""
        await create_case(summary="Low Priority", description="Low", priority="low")
        await create_case(summary="High Priority", description="High", priority="high")

        # Order by priority descending
        result = _case_items(
            await list_cases(order_by="priority", sort="desc", limit=10)
        )

        assert len(result) >= 2

    async def test_list_cases_order_by_created_at(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List cases can be ordered by created_at."""
        await create_case(summary="First Case", description="First")
        await create_case(summary="Second Case", description="Second")

        result_asc = _case_items(
            await list_cases(order_by="created_at", sort="asc", limit=10)
        )
        result_desc = _case_items(
            await list_cases(order_by="created_at", sort="desc", limit=10)
        )
        # The order should be different
        if len(result_asc) >= 2 and len(result_desc) >= 2:
            assert result_asc[0]["id"] != result_desc[0]["id"]


# =============================================================================
# search_cases characterization tests
# =============================================================================


@pytest.mark.anyio
class TestSearchCases:
    """Characterization tests for search_cases UDF alias behavior."""

    async def test_search_cases_matches_list_cases(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """search_cases should return the same result as list_cases."""
        await create_case(summary="Case A", description="A")
        await create_case(summary="Case B", description="B")

        listed = _case_items(
            await list_cases(limit=10, order_by="created_at", sort="desc")
        )
        searched = _case_items(
            await search_cases(limit=10, order_by="created_at", sort="desc")
        )

        TypeAdapter(list[types.CaseReadMinimal]).validate_python(searched)
        assert searched == listed

    async def test_search_cases_respects_limit(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """search_cases should apply the same limit semantics as list_cases."""
        for i in range(5):
            await create_case(summary=f"Case {i}", description=f"Description {i}")

        searched = _case_items(await search_cases(limit=3))
        listed = _case_items(await list_cases(limit=3))

        assert len(searched) == 3
        assert searched == listed

    async def test_search_cases_matches_list_cases_with_filters(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """search_cases should preserve list_cases filtering behavior."""
        await create_case(
            summary="Investigate malware alert",
            description="High confidence match",
            status="new",
            priority="high",
            severity="critical",
        )
        await create_case(
            summary="Routine phishing triage",
            description="Low confidence signal",
            status="closed",
            priority="low",
            severity="low",
        )

        listed = _case_items(await list_cases(limit=10))
        searched = _case_items(
            await search_cases(
                search_term="malware",
                status="new",
                priority="high",
                severity="critical",
                limit=10,
            )
        )

        assert len(listed) >= len(searched)
        assert len(searched) == 1
        assert searched[0]["summary"] == "Investigate malware alert"

    async def test_search_cases_short_id_and_structured_filters_reach_server(
        self, db, session: AsyncSession, cases_ctx: Role
    ) -> None:
        target = await create_case(
            summary="Synthetic exact case",
            description="Synthetic",
            priority="critical",
            payload={"value": "synthetic"},
        )
        other = await create_case(
            summary="Synthetic unrelated case", description="Synthetic", priority="low"
        )
        case_id = str(target["id"])
        target_read = await get_case(case_id=case_id)
        by_short_id = _case_items(await search_cases(short_id=target_read["short_id"]))
        assert [str(item["id"]) for item in by_short_id] == [case_id]
        filters = {
            "or": [
                {"field": "priority", "op": "eq", "value": "critical"},
                {"field": "summary", "op": "contains", "value": "no match"},
            ]
        }
        by_filters = _case_items(await search_cases(filters=filters))
        assert [str(item["id"]) for item in by_filters] == [case_id]
        assert not _case_items(
            await search_cases(
                short_id=target_read["short_id"], case_id=str(other["id"])
            )
        )
        assert not _case_items(
            await search_cases(
                short_id=target_read["short_id"],
                filters={"field": "priority", "op": "eq", "value": "low"},
            )
        )
        items = _case_items(
            await search_cases(
                short_id=target_read["short_id"],
                case_id=case_id,
                filters=filters,
                include_payload=True,
            )
        )
        assert [str(item["id"]) for item in items] == [case_id]
        assert items[0].get("payload") == {"value": "synthetic"}
        page = await search_cases(
            case_id=case_id, filters=filters, paginate=True, include_count=False
        )
        assert isinstance(page, dict) and page["total_estimate"] is None
        assert [str(item["id"]) for item in page["items"]] == [case_id]


# =============================================================================
# delete_case characterization tests
# =============================================================================


@pytest.mark.anyio
class TestDeleteCase:
    """Characterization tests for delete_case UDF."""

    async def test_delete_case_removes_case(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Delete case removes the case."""
        created = await create_case(
            summary="To Be Deleted",
            description="This case will be deleted",
        )

        await delete_case(case_id=str(created["id"]))

        # Verify case is gone
        with pytest.raises(SDKNotFoundError):
            await get_case(case_id=str(created["id"]))

    async def test_delete_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Delete case with invalid ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await delete_case(case_id=fake_id)


# =============================================================================
# create_comment characterization tests
# =============================================================================


@pytest.mark.anyio
class TestCreateComment:
    """Characterization tests for create_comment UDF."""

    async def test_create_comment_adds_comment(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create comment adds a comment to the case."""
        case = await create_case(
            summary="Case with Comment",
            description="Test case",
        )

        result = await create_comment(
            case_id=str(case["id"]),
            content="This is a test comment.",
        )

        # Validate against SDK type
        TypeAdapter(types.CaseComment).validate_python(result)

        assert result["content"] == "This is a test comment."
        assert "id" in result
        assert "created_at" in result

    async def test_create_comment_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create comment with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await create_comment(
                case_id=fake_id,
                content="Test comment",
            )

    async def test_create_comment_with_parent_id(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create comment as a reply to another comment."""
        case = await create_case(
            summary="Case with Threaded Comments",
            description="Test case",
        )

        # Create parent comment
        parent = await create_comment(
            case_id=str(case["id"]),
            content="Parent comment",
        )

        # Create reply
        reply = await create_comment(
            case_id=str(case["id"]),
            content="Reply to parent",
            parent_id=str(parent["id"]),
        )

        assert reply["content"] == "Reply to parent"
        assert str(reply["parent_id"]) == str(parent["id"])

    async def test_reply_to_comment_helper(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Convenience reply helper should create a reply comment."""
        case = await create_case(
            summary="Case with Reply Helper",
            description="Test case",
        )
        parent = await create_comment(
            case_id=str(case["id"]),
            content="Parent comment",
        )

        reply = await reply_to_comment(
            case_id=str(case["id"]),
            parent_comment_id=str(parent["id"]),
            content="Reply helper content",
        )

        assert reply["content"] == "Reply helper content"
        assert str(reply["parent_id"]) == str(parent["id"])


# =============================================================================
# update_comment characterization tests
# =============================================================================


@pytest.mark.anyio
class TestUpdateComment:
    """Characterization tests for update_comment UDF."""

    async def test_update_comment_modifies_content(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update comment modifies the comment content."""
        case = await create_case(
            summary="Case with Comment",
            description="Test case",
        )
        comment = await create_comment(
            case_id=str(case["id"]),
            content="Original content",
        )

        result = await update_comment(
            comment_id=str(comment["id"]),
            content="Updated content",
        )

        assert result["content"] == "Updated content"

    async def test_update_comment_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Update comment with invalid ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await update_comment(
                comment_id=fake_id,
                content="Updated content",
            )

    def test_update_comment_does_not_accept_parent_id(self):
        """The UDF surface only supports content updates."""
        with pytest.raises(TypeError):
            cast(Any, update_comment)(
                comment_id=str(uuid.uuid4()),
                content="Updated content",
                parent_id=str(uuid.uuid4()),
            )


# =============================================================================
# list_comments characterization tests
# =============================================================================


@pytest.mark.anyio
class TestListComments:
    """Characterization tests for list_comments UDF."""

    async def test_list_comments_returns_case_comments(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List comments returns all comments for a case."""
        case = await create_case(
            summary="Case with Comments",
            description="Test case",
        )
        await create_comment(case_id=str(case["id"]), content="Comment 1")
        await create_comment(case_id=str(case["id"]), content="Comment 2")

        result = await list_comments(case_id=str(case["id"]))

        # Validate against SDK type
        TypeAdapter(list[types.CaseCommentRead]).validate_python(result)

        assert isinstance(result, list)
        assert len(result) == 2
        contents = [c["content"] for c in result]
        assert "Comment 1" in contents
        assert "Comment 2" in contents

    async def test_list_comments_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List comments with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await list_comments(case_id=fake_id)


@pytest.mark.anyio
class TestListCommentThreads:
    """Characterization tests for threaded comment reads."""

    async def test_list_comment_threads_returns_grouped_threads(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        case = await create_case(
            summary="Case with comment threads",
            description="Test case",
        )
        top_level = await create_comment(case_id=str(case["id"]), content="Top level")
        await create_comment(
            case_id=str(case["id"]),
            content="Reply one",
            parent_id=str(top_level["id"]),
        )
        await create_comment(case_id=str(case["id"]), content="Second thread")

        result = await list_comment_threads(case_id=str(case["id"]))

        TypeAdapter(list[types.CaseCommentThreadRead]).validate_python(result)

        assert len(result) == 2
        first_thread = result[0]
        assert first_thread["comment"]["content"] == "Top level"
        assert first_thread["reply_count"] == 1
        assert len(first_thread["replies"]) == 1
        assert first_thread["replies"][0]["content"] == "Reply one"

    async def test_get_comment_thread_by_reply_id(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        case = await create_case(
            summary="Case with reply lookup",
            description="Test case",
        )
        parent = await create_comment(
            case_id=str(case["id"]),
            content="Parent comment",
        )
        reply = await create_comment(
            case_id=str(case["id"]),
            content="Reply comment",
            parent_id=str(parent["id"]),
        )

        result = await get_comment_thread(comment_id=str(reply["id"]))

        TypeAdapter(types.CaseCommentThreadRead).validate_python(result)

        assert str(result["comment"]["id"]) == str(parent["id"])
        assert len(result["replies"]) == 1
        assert str(result["replies"][0]["id"]) == str(reply["id"])


# =============================================================================
# add_case_tag and remove_case_tag characterization tests
# =============================================================================


@pytest.mark.anyio
class TestCaseTags:
    """Characterization tests for case tag UDFs."""

    async def test_add_case_tag_creates_and_adds_tag(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Add case tag with create_if_missing creates the tag."""
        case = await create_case(
            summary="Case with Tag",
            description="Test case",
        )

        result = await add_case_tag(
            case_id=str(case["id"]),
            tag="test-tag-" + uuid.uuid4().hex[:8],
            create_if_missing=True,
        )

        assert "id" in result
        assert "name" in result or "ref" in result

    async def test_add_case_tag_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Add case tag without create_if_missing raises when tag doesn't exist."""
        case = await create_case(
            summary="Case for Tag Error",
            description="Test case",
        )

        with pytest.raises(SDKNotFoundError):
            await add_case_tag(
                case_id=str(case["id"]),
                tag="nonexistent-tag-" + uuid.uuid4().hex[:8],
                create_if_missing=False,
            )

    async def test_add_case_tag_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Add case tag with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await add_case_tag(
                case_id=fake_id,
                tag="some-tag",
                create_if_missing=True,
            )

    async def test_remove_case_tag_removes_tag(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Remove case tag removes the tag from the case."""
        case = await create_case(
            summary="Case with Tag",
            description="Test case",
        )
        tag_name = "remove-tag-" + uuid.uuid4().hex[:8]
        await add_case_tag(
            case_id=str(case["id"]),
            tag=tag_name,
            create_if_missing=True,
        )

        # Should not raise
        await remove_case_tag(case_id=str(case["id"]), tag=tag_name)

    async def test_remove_case_tag_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Remove case tag with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await remove_case_tag(case_id=fake_id, tag="some-tag")


# =============================================================================
# list_case_events characterization tests
# =============================================================================


@pytest.mark.anyio
class TestListCaseEvents:
    """Characterization tests for list_case_events UDF."""

    async def test_list_case_events_returns_events(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List case events returns events for the case."""
        case = await create_case(
            summary="Case with Events",
            description="Test case",
        )

        result = await list_case_events(case_id=str(case["id"]))

        # Validate against SDK type
        TypeAdapter(types.CaseEventsWithUsers).validate_python(result)

        # Should return a dict with events and users lists
        assert isinstance(result, dict)
        assert "events" in result
        assert "users" in result
        assert isinstance(result["events"], list)
        # Creating a case should generate at least one event
        assert len(result["events"]) >= 1

    async def test_list_case_events_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List case events with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await list_case_events(case_id=fake_id)

    async def test_list_case_events_invalid_uuid_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List case events with invalid UUID format raises SDKValidationError."""
        with pytest.raises(SDKValidationError):
            await list_case_events(case_id="not-a-uuid")


# =============================================================================
# case task characterization tests
# =============================================================================


@pytest.mark.anyio
class TestCaseTasks:
    """Characterization tests for case task UDFs."""

    async def test_create_task_returns_task(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create task returns task data."""
        case = await create_case(
            summary="Case with Task",
            description="Test case",
        )

        result = await create_task(
            case_id=str(case["id"]),
            title="Investigate alert",
            description="Check the alert details",
            priority="high",
            status="todo",
        )

        TypeAdapter(types.CaseTaskRead).validate_python(result)

        assert result["title"] == "Investigate alert"
        assert result["priority"] == "high"
        assert result["status"] == "todo"
        assert str(result["case_id"]) == str(case["id"])

    async def test_list_tasks_returns_tasks(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """List tasks returns tasks for the case."""
        case = await create_case(
            summary="Case with Multiple Tasks",
            description="Test case",
        )

        await create_task(
            case_id=str(case["id"]),
            title="Triage",
            description="Initial triage",
        )
        await create_task(
            case_id=str(case["id"]),
            title="Containment",
            description="Contain the incident",
        )

        result = await list_tasks(case_id=str(case["id"]))

        TypeAdapter(list[types.CaseTaskRead]).validate_python(result)
        titles = {task["title"] for task in result}
        assert {"Triage", "Containment"}.issubset(titles)


# =============================================================================
# case duration metrics characterization tests
# =============================================================================


@pytest.mark.anyio
class TestCaseDurationMetrics:
    """Characterization tests for case duration metrics UDF."""

    async def test_get_case_metrics_returns_metrics(
        self,
        db,
        session: AsyncSession,
        cases_ctx: Role,
    ):
        """Get case metrics returns duration metrics for the case."""
        definition_payload = CaseDurationDefinitionCreate(
            name=f"Time to Close {uuid.uuid4().hex[:8]}",
            description="Time from case creation to close",
            start_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CREATED,
            ),
            end_anchor=CaseDurationEventAnchor(
                event_type=CaseEventType.CASE_CLOSED,
            ),
        )

        # Use the test session (SDK path)
        definition_service = CaseDurationDefinitionService(
            session=session, role=cases_ctx
        )
        await definition_service.create_definition(definition_payload)

        case = await create_case(
            summary="Case with Duration Metrics",
            description="Test case",
            status="new",
        )
        await update_case(
            case_id=str(case["id"]),
            status="closed",
        )

        result = await get_case_metrics(case_ids=[str(case["id"])])

        TypeAdapter(list[types.CaseDurationMetric]).validate_python(result)
        assert result
        assert result[0]["case_id"] == str(case["id"])


# =============================================================================
# Attachment characterization tests
# =============================================================================


@pytest.mark.anyio
class TestUploadAttachment:
    """Characterization tests for upload_attachment UDF."""

    async def test_upload_attachment_creates_attachment(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Upload attachment creates an attachment on the case."""
        case = await create_case(
            summary="Case with Attachment",
            description="Test case",
        )

        # Create simple text content
        content = b"This is test content for attachment."
        content_base64 = base64.b64encode(content).decode("utf-8")

        result = await upload_attachment(
            case_id=str(case["id"]),
            file_name="test-file.txt",
            content_base64=content_base64,
            content_type="text/plain",
        )

        # Validate against SDK type
        TypeAdapter(types.CaseAttachmentRead).validate_python(result)

        assert "id" in result
        assert result["file_name"] == "test-file.txt"
        assert result["content_type"] == "text/plain"
        assert result["size"] == len(content)
        assert "sha256" in result
        assert "created_at" in result

    async def test_upload_attachment_invalid_base64_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Upload attachment with invalid base64 raises ValueError."""
        case = await create_case(
            summary="Case for Invalid Upload",
            description="Test case",
        )

        with pytest.raises(SDKValidationError, match="Invalid base64"):
            await upload_attachment(
                case_id=str(case["id"]),
                file_name="test.txt",
                content_base64="not-valid-base64!!!",
                content_type="text/plain",
            )


@pytest.mark.anyio
class TestListAttachments:
    """Characterization tests for list_attachments UDF."""

    async def test_list_attachments_returns_attachments(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """List attachments returns all attachments for a case."""
        case = await create_case(
            summary="Case with Attachments",
            description="Test case",
        )

        # Upload two attachments
        content1 = base64.b64encode(b"Content 1").decode("utf-8")
        content2 = base64.b64encode(b"Content 2").decode("utf-8")

        await upload_attachment(
            case_id=str(case["id"]),
            file_name="file1.txt",
            content_base64=content1,
            content_type="text/plain",
        )
        await upload_attachment(
            case_id=str(case["id"]),
            file_name="file2.txt",
            content_base64=content2,
            content_type="text/plain",
        )

        result = await list_attachments(case_id=str(case["id"]))

        assert isinstance(result, list)
        assert len(result) == 2
        file_names = [a["file_name"] for a in result]
        assert "file1.txt" in file_names
        assert "file2.txt" in file_names

    async def test_list_attachments_empty_case(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """List attachments returns empty list for case with no attachments."""
        case = await create_case(
            summary="Case without Attachments",
            description="Test case",
        )

        result = await list_attachments(case_id=str(case["id"]))

        assert isinstance(result, list)
        assert len(result) == 0


@pytest.mark.anyio
class TestGetAttachment:
    """Characterization tests for get_attachment UDF."""

    async def test_get_attachment_returns_metadata(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment returns attachment metadata."""
        case = await create_case(
            summary="Case for Get Attachment",
            description="Test case",
        )

        content = base64.b64encode(b"Test content").decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="get-test.txt",
            content_base64=content,
            content_type="text/plain",
        )

        result = await get_attachment(
            case_id=str(case["id"]),
            attachment_id=str(uploaded["id"]),
        )

        assert str(result["id"]) == str(uploaded["id"])
        assert result["file_name"] == "get-test.txt"
        assert result["content_type"] == "text/plain"

    async def test_get_attachment_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment with invalid ID raises SDKNotFoundError."""
        case = await create_case(
            summary="Case for Get Attachment Error",
            description="Test case",
        )
        fake_attachment_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await get_attachment(
                case_id=str(case["id"]),
                attachment_id=fake_attachment_id,
            )


@pytest.mark.anyio
class TestDownloadAttachment:
    """Characterization tests for download_attachment UDF."""

    async def test_download_attachment_returns_content(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Download attachment returns content as base64."""
        case = await create_case(
            summary="Case for Download",
            description="Test case",
        )

        original_content = b"Download test content"
        content_base64 = base64.b64encode(original_content).decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="download-test.txt",
            content_base64=content_base64,
            content_type="text/plain",
        )

        result = await download_attachment(
            case_id=str(case["id"]),
            attachment_id=str(uploaded["id"]),
        )

        assert "content_base64" in result
        assert result["file_name"] == "download-test.txt"
        assert result["content_type"] == "text/plain"

        # Verify content matches
        downloaded_content = base64.b64decode(result["content_base64"])
        assert downloaded_content == original_content

    async def test_download_attachment_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Download attachment with invalid ID raises SDKNotFoundError."""
        case = await create_case(
            summary="Case for Download Error",
            description="Test case",
        )
        fake_attachment_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await download_attachment(
                case_id=str(case["id"]),
                attachment_id=fake_attachment_id,
            )


@pytest.mark.anyio
class TestDeleteAttachment:
    """Characterization tests for delete_attachment UDF."""

    async def test_delete_attachment_removes_attachment(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Delete attachment removes the attachment from the case."""
        case = await create_case(
            summary="Case for Delete Attachment",
            description="Test case",
        )

        content = base64.b64encode(b"To be deleted").decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="delete-test.txt",
            content_base64=content,
            content_type="text/plain",
        )

        await delete_attachment(
            case_id=str(case["id"]),
            attachment_id=str(uploaded["id"]),
        )

        # Verify attachment is gone
        with pytest.raises(SDKNotFoundError):
            await get_attachment(
                case_id=str(case["id"]),
                attachment_id=str(uploaded["id"]),
            )

    async def test_delete_attachment_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Delete attachment with invalid ID raises SDKNotFoundError."""
        case = await create_case(
            summary="Case for Delete Error",
            description="Test case",
        )
        fake_attachment_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await delete_attachment(
                case_id=str(case["id"]),
                attachment_id=fake_attachment_id,
            )


# =============================================================================
# assign_user characterization tests
# =============================================================================


@pytest.mark.anyio
class TestAssignUser:
    """Characterization tests for assign_user UDF."""

    async def test_assign_user_assigns_user_to_case(
        self, db, session: AsyncSession, cases_ctx: Role, test_user: User
    ):
        """Assign user assigns a user to the case."""
        case = await create_case(
            summary="Case for Assignment",
            description="Test case",
        )

        result = await assign_user(
            case_id=str(case["id"]),
            assignee_id=str(test_user.id),
        )

        assert str(result["assignee_id"]) == str(test_user.id)

    async def test_assign_user_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, test_user: User
    ):
        """Assign user with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await assign_user(
                case_id=fake_id,
                assignee_id=str(test_user.id),
            )


# =============================================================================
# assign_user_by_email characterization tests
# =============================================================================


@pytest.mark.anyio
class TestAssignUserByEmail:
    """Characterization tests for assign_user_by_email UDF."""

    async def test_assign_user_by_email_assigns_user(
        self, db, session: AsyncSession, cases_ctx: Role, test_user: User
    ):
        """Assign user by email assigns a user to the case."""
        case = await create_case(
            summary="Case for Email Assignment",
            description="Test case",
        )

        result = await assign_user_by_email(
            case_id=str(case["id"]),
            assignee_email=test_user.email,
        )

        assert str(result["assignee_id"]) == str(test_user.id)

    async def test_assign_user_by_email_user_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Assign user by email with invalid email raises SDKNotFoundError."""
        case = await create_case(
            summary="Case for Invalid Email",
            description="Test case",
        )

        with pytest.raises(SDKNotFoundError):
            await assign_user_by_email(
                case_id=str(case["id"]),
                assignee_email="nonexistent@example.com",
            )


# =============================================================================
# get_attachment_download_url characterization tests
# =============================================================================


@pytest.mark.anyio
class TestGetAttachmentDownloadUrl:
    """Characterization tests for get_attachment_download_url UDF."""

    async def test_get_attachment_download_url_returns_url(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment download URL returns a presigned URL string."""
        case = await create_case(
            summary="Case for Download URL",
            description="Test case",
        )

        content = base64.b64encode(b"Content for presigned URL").decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="presigned-test.txt",
            content_base64=content,
            content_type="text/plain",
        )

        result = await get_attachment_download_url(
            case_id=str(case["id"]),
            attachment_id=str(uploaded["id"]),
        )

        assert isinstance(result, str)
        assert result.startswith("http")
        # Presigned URLs contain the bucket and key
        assert "tracecat-attachments" in result or "attachments" in result

    async def test_get_attachment_download_url_with_expiry(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment download URL respects expiry parameter."""
        case = await create_case(
            summary="Case for Download URL Expiry",
            description="Test case",
        )

        content = base64.b64encode(b"Content for expiry test").decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="expiry-test.txt",
            content_base64=content,
            content_type="text/plain",
        )

        result = await get_attachment_download_url(
            case_id=str(case["id"]),
            attachment_id=str(uploaded["id"]),
            expiry=3600,  # 1 hour
        )

        assert isinstance(result, str)
        assert result.startswith("http")

    async def test_get_attachment_download_url_invalid_expiry_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment download URL with invalid expiry raises ValueError."""
        case = await create_case(
            summary="Case for Invalid Expiry",
            description="Test case",
        )

        content = base64.b64encode(b"Content").decode("utf-8")
        uploaded = await upload_attachment(
            case_id=str(case["id"]),
            file_name="invalid-expiry.txt",
            content_base64=content,
            content_type="text/plain",
        )

        # Negative expiry
        with pytest.raises(SDKValidationError, match="positive"):
            await get_attachment_download_url(
                case_id=str(case["id"]),
                attachment_id=str(uploaded["id"]),
                expiry=-1,
            )

        # Expiry > 24 hours
        with pytest.raises(SDKValidationError, match="24 hours"):
            await get_attachment_download_url(
                case_id=str(case["id"]),
                attachment_id=str(uploaded["id"]),
                expiry=86401,
            )

    async def test_get_attachment_download_url_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Get attachment download URL with invalid attachment ID raises SDKNotFoundError."""
        case = await create_case(
            summary="Case for URL Not Found",
            description="Test case",
        )
        fake_attachment_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await get_attachment_download_url(
                case_id=str(case["id"]),
                attachment_id=fake_attachment_id,
            )


# =============================================================================
# Edge case tests
# =============================================================================


@pytest.mark.anyio
class TestEdgeCases:
    """Edge case tests for case UDFs."""

    async def test_create_case_invalid_priority_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create case with invalid priority raises SDKValidationError."""
        with pytest.raises(SDKValidationError):
            await create_case(
                summary="Test Case",
                description="Test",
                priority="invalid_priority",  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    async def test_create_case_invalid_severity_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create case with invalid severity raises SDKValidationError."""
        with pytest.raises(SDKValidationError):
            await create_case(
                summary="Test Case",
                description="Test",
                severity="invalid_severity",  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    async def test_create_case_invalid_status_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Create case with invalid status raises SDKValidationError."""
        with pytest.raises(SDKValidationError):
            await create_case(
                summary="Test Case",
                description="Test",
                status="invalid_status",  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    async def test_get_case_invalid_uuid_format_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Get case with invalid UUID format raises SDKValidationError."""
        with pytest.raises(SDKValidationError):
            await get_case(case_id="not-a-uuid")

    async def test_assign_user_by_email_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role
    ):
        """Assign user by email with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())

        with pytest.raises(SDKNotFoundError):
            await assign_user_by_email(
                case_id=fake_id,
                assignee_email="test@example.com",
            )

    async def test_upload_attachment_case_not_found_raises(
        self, db, session: AsyncSession, cases_ctx: Role, blob_storage_config
    ):
        """Upload attachment with invalid case ID raises SDKNotFoundError."""
        fake_id = str(uuid.uuid4())
        content = base64.b64encode(b"Test content").decode("utf-8")

        with pytest.raises(SDKNotFoundError):
            await upload_attachment(
                case_id=fake_id,
                file_name="test.txt",
                content_base64=content,
                content_type="text/plain",
            )


@pytest.mark.anyio
async def test_list_cases_payload_selection_end_to_end(
    session: AsyncSession, cases_ctx: Role
) -> None:
    """List through the action, client, gateway, and database without changing storage."""
    payload: dict[str, Any] = {
        "": "literal-empty-key",
        "alert_id": "demo-alert-001",
        "score": 42,
        "nullable": None,
        "nested": {
            "source": {
                "ip": "192.0.2.1",
                "port": 443,
                "nullable": None,
                "empty": {},
                "values": [{"value": 1}, None],
                "unused": "omit this sibling",
            },
            "name": "Synthetic source",
        },
        "odd.key": {"": {"quoted'key": False, "unused": True}},
        "items": [1, "two", None],
        "alert.source.ip": "literal-key",
        "quoted'key": False,
        "raw_event": "unused " * 4096,
    }
    deep_object: dict[str, Any] = {"leaf": "deep value"}
    for index in reversed(range(30)):
        deep_object = {f"key_{index}": deep_object}
    payload["deep"] = deep_object
    created = await create_case(
        summary="Synthetic payload selection", description="Example", payload=payload
    )
    default = _case_items(await list_cases())
    assert len(default) == 1 and default[0].get("payload") is None

    selected = _case_items(
        await list_cases(
            payload_fields=[
                "",
                "alert_id",
                "score",
                "nullable",
                "nested",
                "odd.key",
                "deep",
                "items",
                "alert.source.ip",
                "quoted'key",
                "missing",
                "alert_id",
            ],
            include_payload=True,
        )
    )
    TypeAdapter(list[types.CaseReadMinimal]).validate_python(selected)
    assert selected[0].get("payload") == {
        key: value for key, value in payload.items() if key != "raw_event"
    }
    empty_key = _case_items(await list_cases(payload_fields=[""], include_payload=True))
    assert empty_key[0].get("payload") == {"": "literal-empty-key"}
    paths = [
        ["nested", "source", "ip"],
        ["nested", "source", "port"],
        ["nested", "source", "nullable"],
        ["nested", "source", "empty"],
        ["nested", "source", "values"],
        ["nested", "source", "ip"],
        ["nested", "source", "missing"],
        ["nested", "missing", "ip"],
        ["items", "0"],
        ["score", "value"],
        ["nullable", "value"],
        ["odd.key", "", "quoted'key"],
    ]
    expected_nested = {
        "nested": {
            "source": {
                "ip": "192.0.2.1",
                "port": 443,
                "nullable": None,
                "empty": {},
                "values": [{"value": 1}, None],
            }
        },
        "odd.key": {"": {"quoted'key": False}},
    }
    nested = _case_items(await list_cases(payload_paths=paths, include_payload=True))
    assert nested[0].get("payload") == expected_nested
    deepest = _case_items(
        await list_cases(
            payload_paths=[["deep", *[f"key_{i}" for i in range(30)], "leaf"]]
        )
    )
    assert deepest[0].get("payload") == {"deep": deep_object}
    for invalid_paths in [[[]], [["alert_id"]] * 101]:
        with pytest.raises(SDKValidationError):
            await list_cases(payload_paths=invalid_paths)
    maximum_paths = _case_items(await list_cases(payload_paths=[["alert_id"]] * 100))
    assert maximum_paths[0].get("payload") == {"alert_id": "demo-alert-001"}
    # Parent selections win in either order, including top-level field selectors.
    for overlapping in [
        [["nested", "source", "ip"], ["nested", "source"]],
        [["nested", "source"], ["nested", "source", "ip"]],
    ]:
        parent = _case_items(await list_cases(payload_paths=overlapping))
        assert parent[0].get("payload") == {
            "nested": {"source": payload["nested"]["source"]}
        }
    parent = _case_items(
        await list_cases(payload_fields=["nested", "items"], payload_paths=paths)
    )
    assert parent[0].get("payload") == {
        "nested": payload["nested"],
        "items": payload["items"],
        "odd.key": {"": {"quoted'key": False}},
    }
    missing_path = _case_items(
        await list_cases(payload_paths=[["nested", "missing", "ip"]])
    )
    assert missing_path[0].get("payload") == {}
    missing = _case_items(await list_cases(payload_fields=["missing"]))
    assert missing[0].get("payload") == {}
    full = _case_items(
        await list_cases(include_payload=True, payload_fields=[], payload_paths=[])
    )
    assert full[0].get("payload") == payload
    assert (await get_case(case_id=str(created["id"])))["payload"] == payload

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as public:
        response = await public.get(
            "/cases",
            params=[("payload_fields", "alert_id"), ("payload_fields", "score")],
        )
        assert response.status_code == 200
        assert response.json()["items"][0]["payload"] == {
            "alert_id": "demo-alert-001",
            "score": 42,
        }
        response = await public.get("/cases?payload_fields=&include_payload=true")
        assert response.status_code == 200
        assert response.json()["items"][0]["payload"] == {"": "literal-empty-key"}
        response = await public.get(
            "/cases",
            params={"payload_paths": orjson.dumps(paths).decode()},
        )
        assert response.status_code == 200
        assert response.json()["items"][0]["payload"] == expected_nested
        for include_payload, expected in [("true", payload), ("false", None)]:
            response = await public.get(
                "/cases",
                params={"payload_paths": "[]", "include_payload": include_payload},
            )
            assert response.status_code == 200
            assert response.json()["items"][0]["payload"] == expected
        for invalid in [
            "not-json",
            "[[]]",
            "[[0]]",
            orjson.dumps([["a"] * 33]).decode(),
            orjson.dumps([["alert_id"]] * 101).decode(),
        ]:
            response = await public.get("/cases", params={"payload_paths": invalid})
            assert response.status_code == 422


@pytest.mark.anyio
async def test_search_cases_payload_selection_pagination_end_to_end(
    session: AsyncSession, cases_ctx: Role
) -> None:
    """Selected, null, and empty payloads retain case order and continuation metadata."""
    payloads = [
        {
            "alert_id": "demo-alert-001",
            "alert": {
                "source": {"ip": "192.0.2.1", "port": 443, "unused": True},
                "unused": True,
            },
            "nullable": None,
            "raw_event": "unused",
        },
        None,
        {},
    ]
    created_ids = []
    for payload in payloads:
        created = await create_case(
            summary="Synthetic payload page", description="Example", payload=payload
        )
        created_ids.append(str(created["id"]))

    empty_key = _case_items(
        await search_cases(
            limit=1, sort="asc", payload_fields=[""], include_payload=True
        )
    )
    assert empty_key[0].get("payload") == {}

    first = await search_cases(
        search_term="Synthetic payload page",
        limit=2,
        paginate=True,
        order_by="created_at",
        sort="asc",
        payload_fields=["alert_id", "nullable", "missing"],
        payload_paths=[["alert", "source", "ip"], ["alert", "source", "port"]],
    )
    assert not isinstance(first, list)
    assert first["has_more"] and first["next_cursor"]
    assert first["total_estimate"] == 3
    assert [case.get("payload") for case in first["items"]] == [
        {
            "alert_id": "demo-alert-001",
            "nullable": None,
            "alert": {"source": {"ip": "192.0.2.1", "port": 443}},
        },
        None,
    ]
    following = await search_cases(
        search_term="Synthetic payload page",
        limit=2,
        paginate=True,
        order_by="created_at",
        sort="asc",
        cursor=first["next_cursor"],
        payload_fields=["alert_id", "nullable", "missing"],
        payload_paths=[["alert", "source", "ip"], ["alert", "source", "port"]],
        include_payload=False,
    )
    assert not isinstance(following, list)
    assert not following["has_more"]
    assert following["total_estimate"] == 3
    assert [case.get("payload") for case in following["items"]] == [{}]
    assert [
        str(case["id"]) for case in first["items"] + following["items"]
    ] == created_ids

    paths_only = _case_items(
        await search_cases(sort="asc", payload_paths=[["alert", "source", "ip"]])
    )
    assert [case.get("payload") for case in paths_only] == [
        {"alert": {"source": {"ip": "192.0.2.1"}}},
        None,
        {},
    ]

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as public:
        response = await public.get(
            "/cases/search",
            params=[
                ("payload_fields", "alert_id"),
                ("payload_fields", "nullable"),
                ("payload_paths", '[["alert","source","ip"]]'),
                ("sort", "asc"),
            ],
        )
        assert response.status_code == 200
        assert [case["payload"] for case in response.json()["items"]] == [
            {
                "alert_id": "demo-alert-001",
                "nullable": None,
                "alert": {"source": {"ip": "192.0.2.1"}},
            },
            None,
            {},
        ]
        response = await public.get(
            "/cases/search?payload_fields=&include_payload=true&sort=asc"
        )
        assert response.status_code == 200
        assert [case["payload"] for case in response.json()["items"]] == [{}, None, {}]
