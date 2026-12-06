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
from tracecat.db.models import ResponseAction, Workflow
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.response_actions.enums import ResponseActionErrorCode
from tracecat.workspace_sync.adapters.base import SyncMappingService
from tracecat.workspace_sync.adapters.response_action import ResponseActionAdapter
from tracecat.workspace_sync.schemas import (
    MANIFEST_FILENAME,
    RESPONSE_ACTION_ROOT,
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
    spec = ResponseActionResourceSpec(
        id="0B8D7E31-4A2F-4D0C-9C65-7F3A1E52D840", action=ACTION_NAME
    )
    assert spec.id == "0b8d7e31-4a2f-4d0c-9c65-7f3a1e52d840"

    with pytest.raises(ValidationError, match="UUID"):
        ResponseActionResourceSpec(id="isolate-endpoint", action=ACTION_NAME)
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


async def test_with_revert_actions_follows_revert_chains(
    session: AsyncSession, svc_role: Role
) -> None:
    rows = [
        ResponseAction(
            workspace_id=svc_role.workspace_id,
            kind="action",
            action_name=f"core.example.{ref}",
            ref=ref,
        )
        for ref in ("first", "second", "third", "unrelated")
    ]
    session.add_all(rows)
    await session.flush()
    first, second, third, _ = rows
    first.revert_action_id = second.id
    second.revert_action_id = third.id
    await session.flush()
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()

    assert await adapter.with_revert_actions(sync, {first.id}) == {
        first.id,
        second.id,
        third.id,
    }
    assert await adapter.with_revert_actions(sync, {third.id}) == {third.id}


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


async def test_revert_action_round_trips_by_ref(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = ResponseActionAdapter()
    # The file that names the revert action sorts before the one that creates it
    isolate_id, unisolate_id = sorted(str(uuid.uuid4()) for _ in range(2))
    spec = WorkspaceSpec(
        response_actions={
            isolate_id: ResponseActionResourceSpec(
                id=isolate_id,
                ref="isolate_host",
                title="Isolate host",
                action=ACTION_NAME,
                revert_action="unisolate_host",
                revert_args={"host_id": "${{ RUN.result.host_id }}"},
            ),
            unisolate_id: ResponseActionResourceSpec(
                id=unisolate_id,
                ref="unisolate_host",
                title="Unisolate host",
                action="core.http_request",
            ),
        }
    )
    await adapter.import_specs(sync, spec)
    rows = {row.ref: row for row in await _response_actions(session, svc_role)}
    assert rows["isolate_host"].revert_action_id == rows["unisolate_host"].id
    assert rows["unisolate_host"].revert_action_id is None

    projected = (await adapter.project(sync)).specs
    by_ref = {
        cast(ResponseActionResourceSpec, item).ref: cast(
            ResponseActionResourceSpec, item
        )
        for item in projected.values()
    }
    assert by_ref["isolate_host"].revert_action == "unisolate_host"
    assert by_ref["isolate_host"].revert_args == {
        "host_id": "${{ RUN.result.host_id }}"
    }
    assert by_ref["unisolate_host"].revert_action is None

    # A ref no response action has blocks the pull
    broken = spec.response_actions[isolate_id].model_copy(
        update={"revert_action": "missing"}
    )
    with pytest.raises(TracecatValidationError, match="not a response action"):
        await adapter.import_specs(
            sync, spec.model_copy(update={"response_actions": {isolate_id: broken}})
        )

    # Revert args that read more than the run block the pull
    leaking = spec.response_actions[isolate_id].model_copy(
        update={"revert_args": {"token": "${{ SECRETS.edr.TOKEN }}"}}
    )
    with pytest.raises(TracecatValidationError, match="RUN and FN"):
        await adapter.import_specs(
            sync, spec.model_copy(update={"response_actions": {isolate_id: leaking}})
        )

    # Revert args without a revert action block the pull
    orphaned = spec.response_actions[isolate_id].model_copy(
        update={"revert_action": None}
    )
    with pytest.raises(TracecatValidationError, match="need a revert action"):
        await adapter.import_specs(
            sync, spec.model_copy(update={"response_actions": {isolate_id: orphaned}})
        )

    # A file without it removes it
    cleared = spec.response_actions[isolate_id].model_copy(
        update={"revert_action": None, "revert_args": None}
    )
    await adapter.import_specs(
        sync, spec.model_copy(update={"response_actions": {isolate_id: cleared}})
    )
    assert rows["isolate_host"].revert_action_id is None
    assert rows["isolate_host"].revert_args is None
