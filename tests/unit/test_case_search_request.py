from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from tracecat import config
from tracecat.auth.types import Role
from tracecat.cases.constants import (
    MAX_PAYLOAD_FIELDS,
    MAX_PAYLOAD_PATH_KEYS,
    MAX_PAYLOAD_PATHS,
)
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.query import CaseFieldResolver, case_payload_projection
from tracecat.cases.search_adapters import (
    legacy_case_filters,
)
from tracecat.cases.search_schemas import CaseQuery, CaseSearchRequest
from tracecat.cases.search_service import CaseSearchService
from tracecat.db.models import Case
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import PageParams, paginate
from tracecat.query.compiler import compile_filter
from tracecat.query.filters import (
    MAX_FILTER_CONDITIONS,
    MAX_FILTER_VALUES,
    AndClause,
    Condition,
    FilterOp,
)

WORKSPACE_ID = UUID("00000000-0000-4000-8000-000000000001")
CASE_ID = UUID("00000000-0000-4000-8000-000000000002")


@pytest.mark.parametrize("include_details", [False, True])
def test_returned_details_do_not_change_matching(include_details: bool) -> None:
    query = CaseQuery(
        case_id=CASE_ID,
        filters=Condition(field="summary", op=FilterOp.CONTAINS, value="synthetic"),
    )
    request = CaseSearchRequest(
        **query.model_dump(),
        limit=7,
        cursor="synthetic-cursor",
        reverse=True,
        order_by="priority",
        sort="asc",
        include_rows=include_details,
        field_ids=["risk_score"] if include_details else None,
        include_durations=include_details,
        include_payload=include_details,
        include_count=include_details,
    )

    assert request.filters == query.filters
    assert request.case_id == query.case_id
    assert request.hierarchy == "all"
    assert request.limit == 7


@pytest.mark.parametrize("order_by", ["id", "short_id"])
def test_request_preserves_implemented_identity_sort_options(order_by: str) -> None:
    request = CaseSearchRequest.model_validate({"order_by": order_by})
    assert request.order_by == order_by


@pytest.mark.parametrize("field", ["workspace_id", "organization_id", "scope"])
def test_query_rejects_authorization_fields(field: str) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CaseQuery.model_validate({field: str(WORKSPACE_ID)})


@pytest.mark.parametrize("field", ["search_term", "short_id"])
def test_query_rejects_nul_and_overlong_text(field: str) -> None:
    for value in ("synthetic\x00text", "x" * 1001):
        with pytest.raises(ValidationError):
            CaseQuery.model_validate({field: value})


def test_query_rejects_incompatible_hierarchy_constraints() -> None:
    with pytest.raises(ValidationError, match="parent_id cannot be combined"):
        CaseQuery(parent_id=CASE_ID, hierarchy="top_level")


@pytest.mark.parametrize("limit", [0, config.TRACECAT__LIMIT_CURSOR_MAX + 1])
def test_request_retains_cursor_pagination_limits(limit: int) -> None:
    with pytest.raises(ValidationError):
        CaseSearchRequest(limit=limit)


@pytest.mark.parametrize("field", ["order_by", "sort", "hierarchy"])
def test_request_rejects_unsupported_finite_options(field: str) -> None:
    with pytest.raises(ValidationError):
        CaseSearchRequest.model_validate({field: "unsupported"})


def test_query_retains_shared_filter_and_projection_limits() -> None:
    with pytest.raises(ValidationError, match="maximum condition count"):
        CaseQuery.model_validate(
            {
                "filters": {
                    "or": [
                        {"field": "summary", "op": "eq", "value": "synthetic"}
                        for _ in range(MAX_FILTER_CONDITIONS + 1)
                    ]
                }
            }
        )
    with pytest.raises(ValidationError, match="maximum value count"):
        CaseQuery.model_validate(
            {
                "filters": {
                    "field": "tags",
                    "op": "in",
                    "value": ["tag"] * (MAX_FILTER_VALUES + 1),
                }
            }
        )

    fields = [f"synthetic_field_{index}" for index in range(MAX_PAYLOAD_FIELDS)]
    paths = [["synthetic"] * MAX_PAYLOAD_PATH_KEYS] * MAX_PAYLOAD_PATHS
    request = CaseSearchRequest(payload_fields=fields, payload_paths=paths)
    assert request.payload_fields == fields
    assert request.payload_paths == paths
    for selectors in (
        {"payload_fields": [*fields, "one_too_many"]},
        {"payload_paths": [*paths, ["one_too_many"]]},
        {"payload_paths": [[]]},
        {"payload_paths": [["synthetic"] * (MAX_PAYLOAD_PATH_KEYS + 1)]},
    ):
        with pytest.raises(ValidationError):
            CaseSearchRequest.model_validate(selectors)
    with pytest.raises(TracecatValidationError, match="payload fields"):
        case_payload_projection([*fields, "one_too_many"])


@pytest.mark.parametrize("field", ["unknown", "fields.unknown", "durations.total"])
def test_query_compiler_rejects_unknown_or_unsupported_leaves(field: str) -> None:
    query = CaseQuery(filters=Condition(field=field, op=FilterOp.EQ, value="synthetic"))
    assert query.filters is not None
    with pytest.raises(TracecatValidationError, match="unknown field"):
        compile_filter(query.filters, CaseFieldResolver(WORKSPACE_ID, {}))


@pytest.mark.anyio
async def test_legacy_filters_do_not_add_a_level_to_the_explicit_tree() -> None:
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=WORKSPACE_ID,
        organization_id=UUID("00000000-0000-4000-8000-000000000003"),
    )
    query = CaseQuery.model_validate(
        {
            "filters": {
                "not": {
                    "or": [
                        {
                            "and": [
                                {"field": "summary", "op": "eq", "value": "synthetic"}
                            ]
                        }
                    ]
                }
            }
        }
    )
    legacy = legacy_case_filters(status=CaseStatus.NEW)
    assert query.filters is not None and legacy is not None
    # The authored tree is already at the allowed depth; wrapping both trees
    # in another filter group would reject an otherwise valid request.
    with pytest.raises(ValidationError, match="maximum depth"):
        AndClause.model_validate({"and": [query.filters, legacy]})
    hierarchy = AsyncMock()
    hierarchy.resolve_filters.return_value = (None, False)
    service = CaseSearchService(
        AsyncMock(), role, fields=AsyncMock(), hierarchy=hierarchy
    )
    with patch(
        "tracecat.cases.search_service.compile_filter", wraps=compile_filter
    ) as compiler:
        predicates = await service.prepare_query(
            query, case_addons_enabled=False, legacy_filters=legacy
        )
    assert [call.args[0] for call in compiler.call_args_list] == [
        query.filters,
        legacy,
    ]
    assert len(predicates) == 3  # Workspace scope and two independent trees.
    statement = sa.select(Case.id).where(*predicates)
    compiled = statement.compile(dialect=postgresql.dialect())
    assert " AND " in str(compiled)
    assert "synthetic" in compiled.params.values()
    assert [CaseStatus.NEW] in compiled.params.values()


def test_legacy_adapter_preserves_any_tag_and_assignee_or_semantics() -> None:
    adapted = legacy_case_filters(
        status=[CaseStatus.NEW, CaseStatus.NEW],
        priority=CasePriority.CRITICAL,
        severity=[CaseSeverity.HIGH],
        assignee_ids=[CASE_ID, CASE_ID],
        include_unassigned=True,
        tag_refs=["synthetic-tag", "other-tag"],
        dropdown_filters={"verdict": ["selected", "selected"]},
    )
    assert adapted is not None
    assert adapted.model_dump(mode="json") == {
        "and": [
            {"field": "status", "op": "in", "value": ["new"]},
            {"field": "priority", "op": "in", "value": ["critical"]},
            {"field": "severity", "op": "in", "value": ["high"]},
            {
                "or": [
                    {"field": "assignee_id", "op": "in", "value": [str(CASE_ID)]},
                    {"field": "assignee_id", "op": "is_null", "value": None},
                ]
            },
            {"field": "tags", "op": "in", "value": ["synthetic-tag", "other-tag"]},
            {"field": "dropdowns.verdict", "op": "in", "value": ["selected"]},
        ]
    }


def test_case_table_declares_pagination_indexes() -> None:
    table = Case.__table__
    assert isinstance(table, sa.Table)
    indexes = {
        str(index.name): index for index in table.indexes if index.name is not None
    }
    expected_ddls = {
        "ix_case_workspace_updated_at_id": (
            'CREATE INDEX ix_case_workspace_updated_at_id ON "case" '
            "(workspace_id, updated_at DESC, id DESC)"
        ),
        "ix_case_workspace_status_updated_at_id": (
            'CREATE INDEX ix_case_workspace_status_updated_at_id ON "case" '
            "(workspace_id, status, updated_at DESC, id DESC)"
        ),
        "ix_case_workspace_status_created_at_id": (
            'CREATE INDEX ix_case_workspace_status_created_at_id ON "case" '
            "(workspace_id, status, created_at DESC, id DESC)"
        ),
    }
    for name, expected_ddl in expected_ddls.items():
        assert name in indexes
        compiled = str(
            sa.schema.CreateIndex(indexes[name]).compile(dialect=postgresql.dialect())
        )
        assert compiled == expected_ddl


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("order_by", "column"),
    [("updated_at", Case.updated_at), ("created_at", Case.created_at)],
)
async def test_case_search_timestamp_sort_omits_nulls_last_for_index_order(
    order_by: str,
    column: sa.ColumnElement[object],
) -> None:
    executed: list[sa.Select[tuple[Case]]] = []

    async def fake_execute(statement: sa.Select[tuple[Case]]) -> AsyncMock:
        executed.append(statement)
        result = AsyncMock()
        result.all = lambda: []
        return result

    session = AsyncMock()
    session.get_bind = MagicMock(return_value=MagicMock(dialect=postgresql.dialect()))
    session.execute = fake_execute
    stmt = sa.select(Case).where(
        Case.workspace_id == WORKSPACE_ID,
        Case.status == CaseStatus.CLOSED,
    )
    with patch(
        "tracecat.pagination.get_signing_secret",
        return_value="synthetic-signing-secret",
    ):
        await paginate(
            session,
            stmt,
            page=PageParams(limit=100),
            order_by=(column.desc(), Case.id.desc()),
        )
    assert len(executed) == 1
    compiled = str(executed[0].compile(dialect=postgresql.dialect()))
    assert "NULLS LAST" not in compiled
    assert f'ORDER BY "case".{order_by} DESC, "case".id DESC' in compiled
