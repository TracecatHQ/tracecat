import uuid

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.case_types.schemas import CaseTypeCreate, CaseTypeDefinition
from tracecat.case_types.service import CaseTypesService
from tracecat.cases.schemas import CaseFieldCreate
from tracecat.cases.service import CaseFieldsService
from tracecat.db.models import CaseType, CaseTypeVersion, ResponseAction
from tracecat.exceptions import TracecatValidationError
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate
from tracecat.tables.service import TablesService
from tracecat.workspace_sync.adapters.base import SyncMappingService
from tracecat.workspace_sync.adapters.case_type import CaseTypeAdapter
from tracecat.workspace_sync.adapters.registry import (
    POST_WORKFLOW_IMPORT_ADAPTERS,
    RESPONSE_ACTION_RESOURCE_ADAPTER,
)
from tracecat.workspace_sync.schemas import (
    CASE_TYPE_ROOT,
    MANIFEST_FILENAME,
    CaseTypeResourceSpec,
    ResponseActionResourceSpec,
    WorkspaceManifest,
    WorkspaceSpec,
)
from tracecat.workspace_sync.serialization import canonical_json_text
from tracecat.workspace_sync.service import WorkspaceSyncService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


class _SyncService(SyncMappingService):
    service_name = "workspace_sync_test"


@pytest.fixture
async def response_action(session: AsyncSession, svc_role: Role) -> ResponseAction:
    row = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="action",
        action_name="core.transform.reshape",
        ref="reshape",
        title="Reshape",
    )
    session.add(row)
    await session.flush()
    return row


@pytest.fixture
async def workspace_resources(session: AsyncSession, svc_role: Role) -> None:
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(CaseFieldCreate(name="sender_domain", type=SqlType.TEXT))
    await TablesService(session=session, role=svc_role).create_table(
        TableCreate(
            name="iocs",
            columns=[TableColumnCreate(name="indicator", type=SqlType.TEXT)],
        )
    )


CASE_TYPE_SOURCE_ID = "3c1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a44"


def _file(response_action_id: str, name: str = "Phishing") -> dict:
    return {
        "version": 1,
        "type": "case_type",
        "id": CASE_TYPE_SOURCE_ID,
        "ref": "phishing",
        "name": name,
        "fields": ["sender_domain"],
        "tables": ["iocs"],
        "task_groups": [
            {
                "title": "Triage ${{ case.fields.sender_domain }}",
                "tasks": [
                    {
                        "title": "Check ${{ case.fields.sender_domain }}",
                        "description": "${{ case.tables.iocs }}",
                        "priority": "high",
                        "response_action": response_action_id,
                    }
                ],
            }
        ],
        "tasks": [{"title": "Notify reporter"}],
    }


def test_spec_rejects_unsafe_expressions_and_unknown_keys() -> None:
    base = {"id": CASE_TYPE_SOURCE_ID, "ref": "phishing", "name": "Phishing"}
    assert CaseTypeResourceSpec.model_validate(base).definition() == (
        CaseTypeDefinition()
    )
    for bad in (
        {"tasks": [{"title": "${{ FN.now() }}"}]},
        {"tasks": [{"title": "${{ case.fields.not_listed }}"}]},
        {"tasks": [{"title": "Run", "workflow_alias": "isolate"}]},
        {"ref": "Not A Slug"},
        {"id": "phishing"},
    ):
        with pytest.raises(ValidationError):
            CaseTypeResourceSpec.model_validate({**base, **bad})


def test_case_types_import_after_response_actions() -> None:
    order = [adapter.resource_type for adapter in POST_WORKFLOW_IMPORT_ADAPTERS]
    assert order.index(RESPONSE_ACTION_RESOURCE_ADAPTER.resource_type) < order.index(
        CaseTypeAdapter.resource_type
    )


async def test_projection_writes_the_latest_version(
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
    response_action: ResponseAction,
) -> None:
    expected = _file(str(response_action.id))
    await CaseTypesService(session=session, role=svc_role).create_case_type(
        CaseTypeCreate(
            ref="phishing",
            name="Phishing",
            icon="lucide:mail-warning",
            icon_color="#ef4444",
            definition=CaseTypeDefinition.model_validate(
                {
                    key: expected[key]
                    for key in ("fields", "tables", "task_groups", "tasks")
                }
            ),
        )
    )

    projection = await WorkspaceSyncService(
        session=session, role=svc_role
    ).project_workspace(
        resource_ids={CaseTypeAdapter.resource_type: set()},
        create_missing_mappings=False,
    )

    files = {
        path: yaml.safe_load(content)
        for path, content in projection.files.items()
        if path.startswith(f"{CASE_TYPE_ROOT}/")
    }
    assert set(files) == {f"{CASE_TYPE_ROOT}/phishing.yml"}
    written = files[f"{CASE_TYPE_ROOT}/phishing.yml"]
    assert written["ref"] == "phishing"
    assert written["icon"] == "lucide:mail-warning"
    assert written["icon_color"] == "#ef4444"
    # The Git id of a case type that was never synced is its row id
    case_type_id = await session.scalar(
        select(CaseType.id).where(CaseType.ref == "phishing")
    )
    assert written["id"] == str(case_type_id)
    assert written["fields"] == ["sender_domain"]
    assert written["tables"] == ["iocs"]
    task = written["task_groups"][0]["tasks"][0]
    assert task["title"] == "Check ${{ case.fields.sender_domain }}"
    # Stored by ID, written by ref
    assert task["response_action"] == "reshape"
    # The written file parses back into the same spec
    assert CaseTypeResourceSpec.model_validate(written).definition().tasks[0].title == (
        "Notify reporter"
    )


async def test_import_creates_then_versions_only_on_a_changed_definition(
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
    response_action: ResponseAction,
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = CaseTypeAdapter()
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_TYPE_ROOT}/phishing.yml": yaml.safe_dump(
            _file(str(response_action.id))
        ),
    }
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="a" * 40)
    assert diagnostics == []
    assert (
        await adapter.reference_diagnostics(sync, snapshot.spec, paths=snapshot.paths)
        == []
    )

    async def versions() -> list[int]:
        return list(
            await session.scalars(
                select(CaseTypeVersion.version)
                .join(CaseType, CaseType.id == CaseTypeVersion.case_type_id)
                .where(CaseType.workspace_id == svc_role.workspace_id)
                .order_by(CaseTypeVersion.version)
            )
        )

    (imported,) = await adapter.import_specs(sync, snapshot.spec)
    assert imported.source_id == CASE_TYPE_SOURCE_ID
    assert await versions() == [1]
    stored = await session.scalar(select(CaseTypeVersion.definition))
    assert stored is not None
    assert stored["task_groups"][0]["tasks"][0]["response_action"] == str(
        response_action.id
    )

    # The same definition naming the response action by ref is not a new version
    by_ref = CaseTypeResourceSpec.model_validate(_file("reshape"))
    await adapter.import_specs(
        sync, WorkspaceSpec(case_types={CASE_TYPE_SOURCE_ID: by_ref})
    )
    assert await versions() == [1]

    # The same definition with a new name is not a new version
    retitled = CaseTypeResourceSpec.model_validate(
        _file(str(response_action.id), name="Phishing email")
    )
    await adapter.import_specs(
        sync, WorkspaceSpec(case_types={CASE_TYPE_SOURCE_ID: retitled})
    )
    assert await versions() == [1]
    case_type = await session.scalar(
        select(CaseType).where(CaseType.id == imported.local_id)
    )
    assert case_type is not None and case_type.name == "Phishing email"

    changed = _file(str(response_action.id))
    changed["tasks"] = []
    await adapter.import_specs(
        sync,
        WorkspaceSpec(
            case_types={
                CASE_TYPE_SOURCE_ID: CaseTypeResourceSpec.model_validate(changed)
            }
        ),
    )
    assert await versions() == [1, 2]


async def test_missing_references_block_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    adapter = CaseTypeAdapter()
    missing_action = str(uuid.uuid4())
    spec = WorkspaceSpec(
        case_types={
            CASE_TYPE_SOURCE_ID: CaseTypeResourceSpec.model_validate(
                _file(missing_action)
            )
        }
    )
    paths = {adapter.resource_type: {CASE_TYPE_SOURCE_ID: "case_types/phishing.yml"}}

    (diagnostic,) = await adapter.reference_diagnostics(sync, spec, paths=paths)

    assert diagnostic.workflow_path == "case_types/phishing.yml"
    assert diagnostic.error_type == "dependency"
    for name in ("sender_domain", "iocs", missing_action):
        assert name in diagnostic.message
    by_ref = WorkspaceSpec(
        case_types={
            CASE_TYPE_SOURCE_ID: CaseTypeResourceSpec.model_validate(
                _file("missing_ref")
            )
        }
    )
    (diagnostic,) = await adapter.reference_diagnostics(sync, by_ref, paths=paths)
    assert "missing_ref" in diagnostic.message
    # A ref that arrives in the same commit is not missing
    by_ref.response_actions["9d1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a45"] = (
        ResponseActionResourceSpec(
            id="9d1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a45",
            ref="missing_ref",
            action="core.transform.reshape",
        )
    )
    (diagnostic,) = await adapter.reference_diagnostics(sync, by_ref, paths=paths)
    assert "missing_ref" not in diagnostic.message

    # A ref the same commit renames away is missing after the pull
    existing = ResponseAction(
        workspace_id=svc_role.workspace_id,
        kind="action",
        action_name="core.transform.reshape",
        ref="old_ref",
    )
    session.add(existing)
    await session.flush()
    renaming = WorkspaceSpec(
        case_types={
            CASE_TYPE_SOURCE_ID: CaseTypeResourceSpec.model_validate(_file("old_ref"))
        },
        response_actions={
            str(existing.id): ResponseActionResourceSpec(
                id=str(existing.id), ref="new_ref", action="core.transform.reshape"
            )
        },
    )
    (diagnostic,) = await adapter.reference_diagnostics(sync, renaming, paths=paths)
    assert "old_ref" in diagnostic.message
    with pytest.raises(TracecatValidationError):
        await adapter.import_specs(sync, spec)


async def test_pull_preview_shows_a_same_named_case_type_as_modified(
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
    response_action: ResponseAction,
) -> None:
    # A local case type that was never synced, so its Git id is its row id
    await CaseTypesService(session=session, role=svc_role).create_case_type(
        CaseTypeCreate(ref="phishing", name="Phishing")
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        {
            MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
            f"{CASE_TYPE_ROOT}/phishing.yml": yaml.safe_dump(
                _file(str(response_action.id), name="Retitled")
            ),
        },
        commit_sha="a" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(snapshot, sync_schedules=False)

    (diff,) = [d for d in diffs if d.resource_type == CaseTypeAdapter.resource_type]
    assert diff.source_id == CASE_TYPE_SOURCE_ID
    assert diff.change_type == "modified"
    assert "-name: Phishing" in diff.diff
