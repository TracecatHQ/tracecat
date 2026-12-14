import uuid
from typing import cast

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.content_pack.constants import BUILTIN_NAME_PREFIX
from tracecat.content_pack.types import BUILTIN_NAME_PREFIX as TYPES_BUILTIN_NAME_PREFIX
from tracecat.db.models import AgentPreset, ResponseAction, Workflow
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.response_actions.enums import ResponseActionErrorCode
from tracecat.workspace_sync.adapters.base import SyncMappingService
from tracecat.workspace_sync.adapters.case_type import _local_response_action_id
from tracecat.workspace_sync.adapters.response_action import ResponseActionAdapter
from tracecat.workspace_sync.schemas import (
    MANIFEST_FILENAME,
    RESPONSE_ACTION_ROOT,
    ResponseActionCallSpec,
    ResponseActionResourceSpec,
    WorkspaceManifest,
    WorkspaceSpec,
)
from tracecat.workspace_sync.serialization import canonical_json_text
from tracecat.workspace_sync.service import WorkspaceSyncService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

ACTION_NAME = "core.transform.reshape"


class _SyncService(SyncMappingService):
    service_name = "workspace_sync_test"


async def _workflow(
    session: AsyncSession, role: Role, title: str, alias: str | None = None
) -> Workflow:
    workflow = Workflow(
        title=title,
        description="",
        status="offline",
        workspace_id=role.workspace_id,
        alias=alias,
    )
    session.add(workflow)
    await session.flush()
    return workflow


async def _response_actions(session: AsyncSession, role: Role) -> list[ResponseAction]:
    return list(
        await session.scalars(
            select(ResponseAction)
            .where(ResponseAction.workspace_id == role.workspace_id)
            .order_by(ResponseAction.created_at)
        )
    )


def test_spec_requires_a_uuid_id_and_exactly_one_target() -> None:
    assert TYPES_BUILTIN_NAME_PREFIX == BUILTIN_NAME_PREFIX == "tc_"
    spec = ResponseActionResourceSpec(
        id="0B8D7E31-4A2F-4D0C-9C65-7F3A1E52D840", action=ACTION_NAME
    )
    assert spec.id == "0b8d7e31-4a2f-4d0c-9c65-7f3a1e52d840"
    pack_spec = ResponseActionResourceSpec(
        id="content_pack:tc_contain_host", workflow_alias="tc_contain_host"
    )
    assert pack_spec.id == "content_pack:tc_contain_host"

    with pytest.raises(ValidationError, match="UUID"):
        ResponseActionResourceSpec(id="isolate-endpoint", action=ACTION_NAME)
    with pytest.raises(ValidationError, match="UUID"):
        ResponseActionResourceSpec(
            id="content_pack:not_a_valid_source_ref",
            workflow_alias="tc_contain_host",
        )
    with pytest.raises(ValidationError, match="exactly one"):
        ResponseActionResourceSpec(id=str(uuid.uuid4()))
    with pytest.raises(ValidationError, match="exactly one"):
        ResponseActionResourceSpec(
            id=str(uuid.uuid4()), workflow_alias="isolate", workflow_id="wf_abc"
        )
    with pytest.raises(ValidationError, match="workflows only"):
        ResponseActionResourceSpec(
            id=str(uuid.uuid4()), action=ACTION_NAME, icon="lucide:shield"
        )


def test_spec_classification_checks_format_but_allows_newer_catalog_ids() -> None:
    def spec(classification: dict[str, list[str]]) -> ResponseActionResourceSpec:
        return ResponseActionResourceSpec.model_validate(
            {
                "id": str(uuid.uuid4()),
                "action": ACTION_NAME,
                "classification": classification,
            }
        )

    classification = spec({"defend": ["D3-PT", "D3-NEWER", "D3-PT"]}).classification
    assert classification is not None
    assert classification.defend == ["D3-NEWER", "D3-PT"]
    assert spec({"defend": []}).classification is None
    for invalid in ({"defend": ["d3-pt"]}, {"unknown_framework": ["X-1"]}):
        with pytest.raises(ValidationError):
            spec(invalid)


async def test_content_pack_source_ids_skip_uuid_row_fallbacks(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = _SyncService(session=session, role=svc_role)
    source_id = "content_pack:tc_test_response_action"

    assert await ResponseActionAdapter()._row_for_source_id(service, source_id) is None
    assert await _local_response_action_id(service, source_id) is None


async def test_projection_writes_alias_else_workflow_id_and_kebab_paths(
    session: AsyncSession, svc_role: Role
) -> None:
    with_alias = await _workflow(session, svc_role, "Isolate endpoint", "isolate")
    without_alias = await _workflow(session, svc_role, "Reset credentials")
    isolate = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="workflow",
        workflow_id=with_alias.id,
        ref="contain_host",
        title="Contain Host",
        description="Network-isolate the host.",
        args={"severity": "high"},
        icon="lucide:shield-check",
        icon_color="#ef4444",
        classification={"defend": ["D3-NI", "D3-PT"]},
    )
    reset = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="workflow",
        workflow_id=without_alias.id,
        ref="reset_credentials",
    )
    reshape = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="action",
        action_name=ACTION_NAME,
        ref="reshape",
        title="Reshape",
        args={"value": "${{ TRIGGER.case_id }}"},
    )
    session.add_all([isolate, reset, reshape])
    await session.flush()

    service = WorkspaceSyncService(session=session, role=svc_role)
    projection = await service.project_workspace(
        resource_ids={ResponseActionAdapter.resource_type: set()},
        create_missing_mappings=False,
    )

    files = {
        path: yaml.safe_load(content)
        for path, content in projection.files.items()
        if path.startswith(f"{RESPONSE_ACTION_ROOT}/")
    }
    assert files == {
        f"{RESPONSE_ACTION_ROOT}/contain-host.yml": {
            "version": 1,
            "type": "response_action",
            "id": str(isolate.id),
            "ref": "contain_host",
            "title": "Contain Host",
            "description": "Network-isolate the host.",
            "workflow_alias": "isolate",
            "args": {"severity": "high"},
            "icon": "lucide:shield-check",
            "icon_color": "#ef4444",
            "classification": {"defend": ["D3-NI", "D3-PT"]},
        },
        f"{RESPONSE_ACTION_ROOT}/reset-credentials.yml": {
            "version": 1,
            "type": "response_action",
            "id": str(reset.id),
            "ref": "reset_credentials",
            "title": "Reset credentials",
            "workflow_id": WorkflowUUID.new(without_alias.id).short(),
        },
        f"{RESPONSE_ACTION_ROOT}/reshape.yml": {
            "version": 1,
            "type": "response_action",
            "id": str(reshape.id),
            "ref": "reshape",
            "title": "Reshape",
            "action": ACTION_NAME,
            "args": {"value": "${{ TRIGGER.case_id }}"},
        },
    }


async def test_parse_and_import_creates_then_updates_in_place(
    session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint", "isolate")
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    workflow_ra_id, action_ra_id = str(uuid.uuid4()), str(uuid.uuid4())
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{RESPONSE_ACTION_ROOT}/isolate.yml": yaml.safe_dump(
            {
                "version": 1,
                "type": "response_action",
                "id": workflow_ra_id,
                "title": "Contain host",
                "workflow_alias": "isolate",
                "icon": "logo:tools.slack",
                "classification": {"defend": ["D3-PT", "D3-NI", "D3-NI"]},
            }
        ),
        f"{RESPONSE_ACTION_ROOT}/reshape.yml": yaml.safe_dump(
            {
                "version": 1,
                "type": "response_action",
                "id": action_ra_id,
                "title": "Reshape",
                "action": ACTION_NAME,
                "args": {"value": 1},
            }
        ),
    }
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="a" * 40)
    assert diagnostics == []
    assert (
        await adapter.workflow_reference_diagnostics(
            sync, snapshot.spec, paths=snapshot.paths
        )
        == []
    )

    imported = await adapter.import_specs(sync, snapshot.spec)
    rows = {row.id: row for row in await _response_actions(session, svc_role)}
    by_source = {item.source_id: rows[item.local_id] for item in imported}
    assert by_source[workflow_ra_id].workflow_id == workflow.id
    assert by_source[workflow_ra_id].title == "Contain host"
    assert by_source[workflow_ra_id].icon == "logo:tools.slack"
    assert by_source[workflow_ra_id].classification == {"defend": ["D3-NI", "D3-PT"]}
    assert by_source[action_ra_id].classification == {}
    assert by_source[action_ra_id].action_name == ACTION_NAME
    assert by_source[action_ra_id].args == {"value": 1}
    # A file from before refs gets one from its workflow alias or title
    assert by_source[workflow_ra_id].ref == "isolate"
    assert by_source[action_ra_id].ref == "reshape"

    # The same target under the same id updates the row; the workflow's own
    # title is stored as no override
    await adapter.import_specs(
        sync,
        WorkspaceSpec(
            response_actions={
                workflow_ra_id: ResponseActionResourceSpec(
                    id=workflow_ra_id,
                    title="Isolate endpoint",
                    workflow_alias="isolate",
                )
            }
        ),
    )
    rows_after = await _response_actions(session, svc_role)
    assert len(rows_after) == 2
    updated = next(row for row in rows_after if row.workflow_id == workflow.id)
    assert (updated.title, updated.icon) == (None, None)
    assert updated.classification == {}
    # A file without a ref keeps the one the workspace has
    assert updated.ref == "isolate"


async def test_missing_workflow_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    source_id = str(uuid.uuid4())
    spec = WorkspaceSpec(
        response_actions={
            source_id: ResponseActionResourceSpec(
                id=source_id, title="Isolate", workflow_alias="missing"
            )
        }
    )
    paths = {adapter.resource_type: {source_id: "response_actions/isolate.yml"}}

    diagnostics = await adapter.workflow_reference_diagnostics(sync, spec, paths=paths)

    assert [(d.workflow_path, d.error_type) for d in diagnostics] == [
        ("response_actions/isolate.yml", "dependency")
    ]
    with pytest.raises(TracecatValidationError):
        await adapter.import_specs(sync, spec)


async def test_referenced_workflow_ids_cover_the_selected_response_actions(
    session: AsyncSession, svc_role: Role
) -> None:
    first = await _workflow(session, svc_role, "Isolate endpoint")
    second = await _workflow(session, svc_role, "Reset credentials")
    rows = [
        ResponseAction(
            workspace_id=svc_role.workspace_id, kind="workflow", workflow_id=wf.id
        )
        for wf in (first, second)
    ]
    session.add_all(rows)
    await session.flush()
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()

    assert await adapter.referenced_workflow_ids(sync, {rows[0].id}) == {first.id}
    assert await adapter.referenced_workflow_ids(sync, set()) == {first.id, second.id}


async def test_pull_renames_a_ref_only_while_the_response_action_is_unused(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    source_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    paths = {
        adapter.resource_type: {
            source_id: "response_actions/reshape.yml",
            other_id: "response_actions/other.yml",
        }
    }

    def spec(ref: str) -> WorkspaceSpec:
        return WorkspaceSpec(
            response_actions={
                source_id: ResponseActionResourceSpec(
                    id=source_id, ref=ref, title="Reshape", action=ACTION_NAME
                )
            }
        )

    session.add(
        ResponseAction(
            id=uuid.UUID(source_id),
            workspace_id=svc_role.workspace_id,
            kind="action",
            action_name=ACTION_NAME,
            ref="reshape",
        )
    )
    await session.flush()
    assert await adapter.ref_diagnostics(sync, spec("reshape_case"), paths=paths) == []
    await adapter.import_specs(sync, spec("reshape_case"))
    (row,) = await _response_actions(session, svc_role)
    assert row.ref == "reshape_case"

    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    await CaseTasksService(session=session, role=svc_role).create_task(
        case.id, CaseTaskCreate(title="Run it", response_action_id="reshape_case")
    )

    (diagnostic,) = await adapter.ref_diagnostics(sync, spec("renamed"), paths=paths)
    assert diagnostic.workflow_path == "response_actions/reshape.yml"
    assert diagnostic.error_type == "conflict"
    assert diagnostic.details["code"] == ResponseActionErrorCode.IN_USE.value
    with pytest.raises(TracecatConflictError):
        await adapter.import_specs(sync, spec("renamed"))
    # The rest of the file still syncs while the ref stays
    assert await adapter.ref_diagnostics(sync, spec("reshape_case"), paths=paths) == []

    # A new file cannot take a ref the workspace already uses
    taken = WorkspaceSpec(
        response_actions={
            other_id: ResponseActionResourceSpec(
                id=other_id,
                ref="reshape_case",
                title="Other",
                action="core.http_request",
            )
        }
    )
    (diagnostic,) = await adapter.ref_diagnostics(sync, taken, paths=paths)
    assert diagnostic.details["code"] == ResponseActionErrorCode.REF_TAKEN.value

    # Two files cannot claim one ref
    clash = spec("reshape_case")
    clash.response_actions[other_id] = ResponseActionResourceSpec(
        id=other_id, ref="reshape_case", title="Other", action="core.http_request"
    )
    diagnostics = await adapter.ref_diagnostics(sync, clash, paths=paths)
    assert diagnostics
    assert {diagnostic.details["code"] for diagnostic in diagnostics} == {
        ResponseActionErrorCode.REF_TAKEN.value
    }


async def test_first_pull_adopts_a_response_action_and_keeps_requested_refs_free(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    existing = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="action",
        action_name=ACTION_NAME,
        ref="reshape",
    )
    session.add(existing)
    await session.flush()
    # Sorted first, so the file without a ref is imported first
    legacy_id, adopted_id, named_id = sorted(str(uuid.uuid4()) for _ in range(3))
    spec = WorkspaceSpec(
        response_actions={
            # Same target and ref as the workspace's row, under another id
            adopted_id: ResponseActionResourceSpec(
                id=adopted_id, ref="reshape", action=ACTION_NAME
            ),
            # Its derived ref is the one the next file asks for
            legacy_id: ResponseActionResourceSpec(
                id=legacy_id, title="HTTP request", action="core.http_request"
            ),
            named_id: ResponseActionResourceSpec(
                id=named_id, ref="http_request", action="core.grpc.request"
            ),
        }
    )

    assert await adapter.ref_diagnostics(sync, spec, paths={}) == []
    await adapter.import_specs(sync, spec)

    rows = await _response_actions(session, svc_role)
    assert {row.action_name: row.ref for row in rows} == {
        ACTION_NAME: "reshape",
        "core.http_request": "http_request_2",
        "core.grpc.request": "http_request",
    }
    assert existing.id in {row.id for row in rows}


async def test_preview_allows_a_new_response_action_on_a_vacated_target(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    moved = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="action",
        action_name=ACTION_NAME,
        ref="reshape",
    )
    session.add(moved)
    await session.flush()
    # Sorts before any other id, so only the import order keeps it second
    new_id = str(uuid.UUID(int=0))
    spec = WorkspaceSpec(
        response_actions={
            str(moved.id): ResponseActionResourceSpec(
                id=str(moved.id), ref="reshape", action="core.http_request"
            ),
            new_id: ResponseActionResourceSpec(
                id=new_id, ref="reshape_again", action=ACTION_NAME
            ),
        }
    )

    assert await adapter.ref_diagnostics(sync, spec, paths={}) == []
    await adapter.import_specs(sync, spec)

    rows = await _response_actions(session, svc_role)
    assert {row.action_name: row.ref for row in rows} == {
        "core.http_request": "reshape",
        ACTION_NAME: "reshape_again",
    }


async def test_revert_and_check_round_trip(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    restore = await _workflow(session, svc_role, "Restore database", "restore_database")
    source_id = str(uuid.uuid4())
    response_action = ResponseActionResourceSpec(
        id=source_id,
        ref="delete_database",
        title="Delete database",
        action=ACTION_NAME,
        check=ResponseActionCallSpec(
            action="core.http_request",
            args={"url": "https://example.com/${{ TRIGGER.db_instance_id }}"},
        ),
        revert=ResponseActionCallSpec(
            workflow_alias="restore_database",
            args={"snapshot_id": "${{ RUN.result.final_snapshot_id }}"},
        ),
    )
    spec = WorkspaceSpec(response_actions={source_id: response_action})

    await adapter.import_specs(sync, spec)
    (row,) = await _response_actions(session, svc_role)
    assert (row.revert_workflow_id, row.revert_action_name) == (restore.id, None)
    assert (row.check_workflow_id, row.check_action_name) == (
        None,
        "core.http_request",
    )
    # The workflows that revert and check travel with the response action
    assert await adapter.referenced_workflow_ids(sync, {row.id}) == {restore.id}

    (projected,) = (await adapter.project(sync)).specs.values()
    projected = cast(ResponseActionResourceSpec, projected)
    assert projected.revert == response_action.revert
    assert projected.check == response_action.check

    def with_call(**update: ResponseActionCallSpec | None) -> WorkspaceSpec:
        return WorkspaceSpec(
            response_actions={source_id: response_action.model_copy(update=update)}
        )

    # A workflow found nowhere blocks the pull
    missing = with_call(revert=ResponseActionCallSpec(workflow_alias="missing"))
    diagnostics = await adapter.workflow_reference_diagnostics(
        sync, missing, paths={adapter.resource_type: {source_id: "delete.yml"}}
    )
    assert len(diagnostics) == 1
    with pytest.raises(TracecatValidationError, match="revert workflow"):
        await adapter.import_specs(sync, missing)
    # So do args that read a context they may not
    for slot in ("check", "revert"):
        with pytest.raises(TracecatValidationError, match="RUN.inputs.url"):
            await adapter.import_specs(
                sync,
                with_call(
                    **{
                        slot: ResponseActionCallSpec(
                            action="core.http_request",
                            args={"url": "${{ RUN.inputs.url }}"},
                        )
                    }
                ),
            )
        with pytest.raises(TracecatValidationError, match="ACTIONS"):
            await adapter.import_specs(
                sync,
                with_call(
                    **{
                        slot: ResponseActionCallSpec(
                            workflow_alias="restore_database",
                            args={"url": "${{ ACTIONS.a.result }}"},
                        )
                    }
                ),
            )
    # A check reads the result of a finished run, and the inputs before one
    fallback = {"url": "${{ RUN.result.url || TRIGGER.url }}"}
    await adapter.import_specs(
        sync,
        with_call(
            check=ResponseActionCallSpec(action="core.http_request", args=fallback)
        ),
    )
    assert row.check_args == fallback
    with pytest.raises(ValueError, match="exactly one"):
        ResponseActionCallSpec(args={})

    # A file without them removes them
    await adapter.import_specs(sync, with_call(revert=None, check=None))
    assert (row.revert_workflow_id, row.revert_args) == (None, None)
    assert (row.check_action_name, row.check_args) == (None, None)


async def test_agent_targets_round_trip(session: AsyncSession, svc_role: Role) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    agent = AgentPreset(
        workspace_id=svc_role.workspace_id,
        name="RDS operator",
        slug="rds-operator",
        model_name="test-model",
        model_provider="openai",
    )
    session.add(agent)
    await session.flush()
    source_id = str(uuid.uuid4())
    response_action = ResponseActionResourceSpec(
        id=source_id,
        ref="delete_database",
        agent="rds-operator",
        prompt="Delete ${{ TRIGGER.db_instance_id }}.",
        check=ResponseActionCallSpec(
            agent="rds-operator", prompt="Confirm ${{ TRIGGER.db_instance_id }} exists."
        ),
        revert=ResponseActionCallSpec(
            agent="rds-operator",
            prompt="Restore from ${{ RUN.result.output.snapshot }}.",
        ),
    )

    await adapter.import_specs(
        sync, WorkspaceSpec(response_actions={source_id: response_action})
    )
    (row,) = await _response_actions(session, svc_role)
    assert (row.agent_preset_id, row.prompt) == (agent.id, response_action.prompt)
    assert row.check_agent_preset_id == row.revert_agent_preset_id == agent.id
    assert row.action_name is None and row.workflow_id is None

    (projected,) = (await adapter.project(sync)).specs.values()
    projected = cast(ResponseActionResourceSpec, projected)
    assert (projected.agent, projected.prompt) == ("rds-operator", row.prompt)
    assert projected.revert == response_action.revert
    assert projected.check == response_action.check

    # Agents are not unique targets, so later pulls find the row by its own ID
    def with_update(**update: object) -> WorkspaceSpec:
        update["id"] = str(row.id)
        return WorkspaceSpec(
            response_actions={str(row.id): response_action.model_copy(update=update)}
        )

    # An agent the workspace does not have blocks the pull
    with pytest.raises(TracecatValidationError, match="revert agent"):
        await adapter.import_specs(
            sync,
            with_update(
                revert=ResponseActionCallSpec(agent="missing", prompt="Restore.")
            ),
        )
    # So does a prompt that reads a context it may not
    with pytest.raises(TracecatValidationError, match="RUN"):
        await adapter.import_specs(
            sync, with_update(prompt="Delete ${{ RUN.result.db_instance_id }}.")
        )
    for slot in ("check", "revert"):
        for prompt, message in (
            ("Read ${{ RUN.inputs.db_instance_id }}.", "RUN.inputs.db_instance_id"),
            ("Use ${{ SECRETS.aws.KEY }}.", "SECRETS"),
        ):
            with pytest.raises(TracecatValidationError, match=message):
                await adapter.import_specs(
                    sync,
                    with_update(
                        **{
                            slot: ResponseActionCallSpec(
                                agent="rds-operator", prompt=prompt
                            )
                        }
                    ),
                )
    with pytest.raises(ValueError, match="needs a prompt"):
        ResponseActionCallSpec(agent="rds-operator")
    with pytest.raises(ValueError, match="not args"):
        ResponseActionCallSpec(agent="rds-operator", prompt="Go.", args={"a": 1})

    # A new target replaces the agent, and a file without them removes them
    await adapter.import_specs(
        sync,
        with_update(
            revert=ResponseActionCallSpec(action="core.http_request"), check=None
        ),
    )
    assert (row.revert_agent_preset_id, row.revert_prompt) == (None, None)
    assert row.revert_action_name == "core.http_request"
    assert (row.check_agent_preset_id, row.check_prompt) == (None, None)
