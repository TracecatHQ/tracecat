from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import Table

from tracecat.auth.types import Role
from tracecat.cases.service import CaseFieldsService
from tracecat.db.models import Base
from tracecat.db.tenant_rls import (
    ALL_TENANT_RLS_TABLES,
    GLOBAL_TABLES,
    ORG_OPTIONAL_WORKSPACE_POLICY_TABLES,
    ORG_POLICY_TABLES,
    RLS_BYPASS_CONDITION,
    RLS_CURRENT_WORKSPACE_ID,
    SPECIAL_ORG_POLICY_TABLES,
    SPECIAL_TENANT_POLICY_TABLES,
    SPECIAL_WORKSPACE_POLICY_TABLES,
    WORKSPACE_POLICY_TABLES,
    enable_agent_tag_link_table_rls,
    enable_skill_tag_link_table_rls,
    enable_workspace_table_rls,
    workspace_rls_view_session_subquery,
)
from tracecat.tables.service import TablesService


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for pure unit tests."""
    yield


def _schema_tables() -> list[Table]:
    """Every table the schema declares, mapped or not.

    Subquery-mapped relations (derived membership) never appear here: they are
    not database objects, and RLS applies through the tables they select from.
    """
    return list(Base.metadata.tables.values())


def _mapped_table_names() -> set[str]:
    return {table.name for table in _schema_tables()}


def _mapped_table_names_with_column(column_name: str) -> set[str]:
    return {table.name for table in _schema_tables() if column_name in table.columns}


def test_all_workspace_keyed_models_are_registered_for_tenant_rls() -> None:
    workspace_keyed_tables = _mapped_table_names_with_column("workspace_id")
    covered_workspace_tables = (
        WORKSPACE_POLICY_TABLES
        | ORG_OPTIONAL_WORKSPACE_POLICY_TABLES
        | SPECIAL_WORKSPACE_POLICY_TABLES
    )

    missing_workspace_coverage = workspace_keyed_tables - covered_workspace_tables

    assert not missing_workspace_coverage, (
        "Workspace-keyed SQLAlchemy tables must be registered for tenant RLS: "
        f"{sorted(missing_workspace_coverage)}"
    )


def test_all_org_keyed_models_are_registered_for_tenant_rls() -> None:
    org_keyed_tables = _mapped_table_names_with_column("organization_id")
    covered_org_tables = (
        ORG_POLICY_TABLES
        | ORG_OPTIONAL_WORKSPACE_POLICY_TABLES
        | SPECIAL_ORG_POLICY_TABLES
    )

    missing_org_coverage = org_keyed_tables - covered_org_tables

    assert not missing_org_coverage, (
        "Organization-keyed SQLAlchemy tables must be registered for tenant RLS: "
        f"{sorted(missing_org_coverage)}"
    )


def test_tenant_rls_registry_contains_only_mapped_tables() -> None:
    mapped_tables = _mapped_table_names()
    stale_registry_entries = ALL_TENANT_RLS_TABLES - mapped_tables

    assert not stale_registry_entries, (
        "Tenant RLS registry contains tables that are not mapped in SQLAlchemy: "
        f"{sorted(stale_registry_entries)}"
    )


def test_every_mapped_table_has_tenant_rls_or_a_global_reason() -> None:
    uncovered = _mapped_table_names() - ALL_TENANT_RLS_TABLES - set(GLOBAL_TABLES)

    assert not uncovered, (
        "Every public table needs a tenant RLS policy (tracecat/db/tenant_rls.py) "
        f"or a GLOBAL_TABLES entry with its reason: {sorted(uncovered)}"
    )


def test_global_tables_are_not_also_tenant_scoped() -> None:
    assert not ALL_TENANT_RLS_TABLES & set(GLOBAL_TABLES)
    assert all(reason.strip() for reason in GLOBAL_TABLES.values())


def test_invitation_group_is_registered_for_org_rls() -> None:
    assert "invitation_group" in ORG_POLICY_TABLES


def test_agent_tag_link_is_registered_for_tenant_rls() -> None:
    assert "agent_tag_link" in SPECIAL_TENANT_POLICY_TABLES


def test_agent_tag_link_rls_policy_uses_parent_workspace_scopes() -> None:
    policy_sql = enable_agent_tag_link_table_rls()

    assert 'ALTER TABLE "agent_tag_link" ENABLE ROW LEVEL SECURITY' in policy_sql
    assert "CREATE POLICY rls_policy_agent_tag_link" in policy_sql
    assert "FROM agent_tag" in policy_sql
    assert "agent_tag.id = agent_tag_link.tag_id" in policy_sql
    assert "agent_tag.workspace_id = NULLIF(current_setting" in policy_sql
    assert "FROM agent_preset" in policy_sql
    assert "agent_preset.id = agent_tag_link.preset_id" in policy_sql
    assert "agent_preset.workspace_id = NULLIF(current_setting" in policy_sql
    assert "WITH CHECK" in policy_sql


def test_skill_tag_link_is_registered_for_tenant_rls() -> None:
    assert "skill_tag_link" in SPECIAL_TENANT_POLICY_TABLES


def test_skill_tag_link_rls_policy_uses_parent_workspace_scopes() -> None:
    policy_sql = enable_skill_tag_link_table_rls()

    assert 'ALTER TABLE "skill_tag_link" ENABLE ROW LEVEL SECURITY' in policy_sql
    assert "CREATE POLICY rls_policy_skill_tag_link" in policy_sql
    assert "FROM skill_tag" in policy_sql
    assert "skill_tag.id = skill_tag_link.tag_id" in policy_sql
    assert "skill_tag.workspace_id = NULLIF(current_setting" in policy_sql
    assert "FROM skill" in policy_sql
    assert "skill.id = skill_tag_link.skill_id" in policy_sql
    assert "skill.workspace_id = NULLIF(current_setting" in policy_sql
    assert "WITH CHECK" in policy_sql


def test_dynamic_workspace_rls_targets_workspace_scoped_schemas() -> None:
    session = AsyncMock()
    session.sync_session = MagicMock()
    session.sync_session.info = {}
    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=None,
        service_id="tracecat-service",
    )

    tables_service = TablesService(session=session, role=role)
    case_fields_service = CaseFieldsService(session=session, role=role)

    assert tables_service._get_schema_name().startswith("tables_")
    assert tables_service._full_table_name("alerts").startswith('"tables_')
    assert case_fields_service.schema_name.startswith("custom_fields_")
    assert (
        case_fields_service._table_definition().schema
        == case_fields_service.schema_name
    )


def test_workspace_view_session_subquery_matches_workspace_rls_policy() -> None:
    """View session expressions stay in lockstep with workspace table policies."""
    subquery = workspace_rls_view_session_subquery()

    assert RLS_BYPASS_CONDITION in subquery
    assert RLS_CURRENT_WORKSPACE_ID in subquery

    for table in ("case", "case_search_word"):
        policy_sql = enable_workspace_table_rls(table)
        assert RLS_BYPASS_CONDITION in policy_sql
        assert f"workspace_id = {RLS_CURRENT_WORKSPACE_ID}" in policy_sql
