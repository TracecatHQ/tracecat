import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from sqlalchemy import select

from tracecat.auth.types import Role
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseTag, CaseTrigger, WorkflowDefinition, WorkflowEvent
from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.workflow.case_triggers.schemas import CaseTriggerConfig
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import (
    ExternalWorkflowDefinition,
    WorkflowLayout,
    WorkflowLayoutActionPosition,
    WorkflowLayoutPosition,
    WorkflowLayoutViewport,
)

pytestmark = pytest.mark.usefixtures("registry_version_with_manifest")


@pytest.mark.parametrize(
    "id",
    [
        pytest.param(WorkflowUUID.new_uuid4().to_legacy(), id="legacy"),
        pytest.param(WorkflowUUID.new_uuid4(), id="workflow_uuid"),
        pytest.param(str(WorkflowUUID.new_uuid4()), id="str"),
        pytest.param(WorkflowUUID.new_uuid4().short(), id="short"),
    ],
)
@pytest.mark.anyio
async def test_workflow_can_import(test_role: Role, id: Any):
    dsl = ExternalWorkflowDefinition(
        workflow_id=id,
        definition=DSLInput(
            **{
                "title": "multiple_entrypoints",
                "description": "Test that workflow can have multiple entrypoints",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    },
                    {
                        "ref": "entrypoint_2",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_2"},
                    },
                    {
                        "ref": "entrypoint_3",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_3"},
                    },
                    {
                        "ref": "join",
                        "action": "core.transform.reshape",
                        "args": {
                            "value": {
                                "first": "${{ ACTIONS.entrypoint_1.result }}",
                                "second": "${{ ACTIONS.entrypoint_2.result }}",
                                "third": "${{ ACTIONS.entrypoint_3.result }}",
                            }
                        },
                        "depends_on": ["entrypoint_1", "entrypoint_2", "entrypoint_3"],
                        "join_strategy": "all",
                    },
                ],
                "returns": "${{ ACTIONS.join.result }}",
            }
        ),
    )

    # Import it into the database
    async with WorkflowsManagementService.with_session(test_role) as service:
        import_data = dsl.model_dump(mode="json")

        workflow = await service.create_workflow_from_external_definition(import_data)

        assert workflow.actions and len(workflow.actions) == 4


@pytest.mark.anyio
async def test_workflow_import_case_trigger_creates_tags(test_role: Role):
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "case_trigger_import",
                "description": "Workflow import with case trigger",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    }
                ],
                "returns": "${{ ACTIONS.entrypoint_1.result }}",
            }
        ),
        case_trigger=CaseTriggerConfig(
            status="offline",
            event_types=[],
            tag_filters=["phishing"],
        ),
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        import_data = dsl.model_dump(mode="json")
        workflow = await service.create_workflow_from_external_definition(import_data)

        stmt = select(CaseTrigger).where(CaseTrigger.workflow_id == workflow.id)
        result = await service.session.execute(stmt)
        case_trigger = result.scalar_one()
        assert case_trigger.tag_filters == ["phishing"]

        tag_stmt = select(CaseTag).where(
            CaseTag.workspace_id == workflow.workspace_id, CaseTag.ref == "phishing"
        )
        tag_result = await service.session.execute(tag_stmt)
        assert tag_result.scalar_one().ref == "phishing"

        # One commit: the import is a single created event with one change set.
        events = await service.session.execute(
            select(WorkflowEvent.type, WorkflowEvent.change_set_id).where(
                WorkflowEvent.workflow_id == workflow.id
            )
        )
        [(event_type, change_set_id)] = events.tuples().all()
        assert event_type == WorkflowEventType.WORKFLOW_CREATED
        assert change_set_id is not None


@pytest.mark.anyio
async def test_workflow_import_online_case_trigger_returns_loaded_updated_at(
    test_role: Role,
) -> None:
    external = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "online_case_trigger_import",
                "description": "Workflow import with an online case trigger",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    }
                ],
                "returns": "${{ ACTIONS.entrypoint_1.result }}",
            }
        ),
        case_trigger=CaseTriggerConfig(
            status="online",
            event_types=[CaseEventType.CASE_CREATED],
        ),
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        workflow = await service.create_workflow_from_external_definition(
            external.model_dump(mode="json")
        )

        assert workflow.version == 1
        assert workflow.updated_at is not None


def test_external_workflow_definition_omits_empty_case_trigger():
    workflow_id = WorkflowUUID.new_uuid4()
    external = ExternalWorkflowDefinition.from_database(
        cast(
            WorkflowDefinition,
            SimpleNamespace(
                workspace_id=uuid.uuid4(),
                workflow_id=workflow_id,
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
                updated_at=datetime(2024, 1, 1, tzinfo=UTC),
                version=1,
                content={
                    "title": "empty_case_trigger",
                    "description": "Export should omit inert case triggers",
                    "entrypoint": {"expects": {}, "ref": None},
                    "actions": [
                        {
                            "ref": "entrypoint_1",
                            "action": "core.transform.reshape",
                            "args": {"value": "ENTRYPOINT_1"},
                        }
                    ],
                },
                workflow=SimpleNamespace(
                    trigger_position_x=0.0,
                    trigger_position_y=0.0,
                    viewport_x=0.0,
                    viewport_y=0.0,
                    viewport_zoom=1.0,
                    actions=[],
                    case_trigger=SimpleNamespace(
                        status="offline",
                        event_types=[],
                        tag_filters=[],
                    ),
                ),
            ),
        )
    )

    assert external.case_trigger is None


def test_external_workflow_definition_includes_layout():
    workflow_id = WorkflowUUID.new_uuid4()
    external = ExternalWorkflowDefinition.from_database(
        cast(
            WorkflowDefinition,
            SimpleNamespace(
                workspace_id=uuid.uuid4(),
                workflow_id=workflow_id,
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
                updated_at=datetime(2024, 1, 1, tzinfo=UTC),
                version=1,
                content={
                    "title": "layout_export",
                    "description": "Export should preserve layout",
                    "entrypoint": {"expects": {}, "ref": None},
                    "actions": [
                        {
                            "ref": "entrypoint_1",
                            "action": "core.transform.reshape",
                            "args": {"value": "ENTRYPOINT_1"},
                        }
                    ],
                },
                workflow=SimpleNamespace(
                    trigger_position_x=12.0,
                    trigger_position_y=24.0,
                    viewport_x=30.0,
                    viewport_y=40.0,
                    viewport_zoom=1.5,
                    actions=[
                        SimpleNamespace(
                            ref="entrypoint_1",
                            position_x=100.0,
                            position_y=200.0,
                        )
                    ],
                    case_trigger=SimpleNamespace(
                        status="offline",
                        event_types=[],
                        tag_filters=[],
                    ),
                ),
            ),
        )
    )

    assert external.layout is not None
    assert external.layout.trigger == WorkflowLayoutPosition(x=12.0, y=24.0)
    assert external.layout.viewport == WorkflowLayoutViewport(x=30.0, y=40.0, zoom=1.5)
    assert external.layout.actions == [
        WorkflowLayoutActionPosition(ref="entrypoint_1", x=100.0, y=200.0)
    ]


@pytest.mark.anyio
async def test_workflow_import_ignores_empty_case_trigger(test_role: Role):
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "empty_case_trigger_import",
                "description": "Workflow import with inert case trigger",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    }
                ],
                "returns": "${{ ACTIONS.entrypoint_1.result }}",
            }
        ),
        case_trigger=CaseTriggerConfig(
            status="offline",
            event_types=[],
            tag_filters=[],
        ),
    )

    with patch(
        "tracecat.workflow.management.management.CaseTriggersService"
    ) as case_trigger_service_cls:
        async with WorkflowsManagementService.with_session(test_role) as service:
            workflow = await service.create_workflow_from_external_definition(
                dsl.model_dump(mode="json")
            )

        assert workflow.id is not None
        case_trigger_service_cls.assert_not_called()


@pytest.mark.anyio
async def test_workflow_import_preserves_error_path_dependencies(
    test_role: Role,
) -> None:
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "error_path_import",
                "description": "Workflow import with error path dependencies",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "reshape",
                        "action": "core.transform.reshape",
                        "args": {"value": 1},
                    },
                    {
                        "ref": "reshape2",
                        "action": "core.transform.reshape",
                        "args": {"value": 2},
                        "depends_on": ["reshape"],
                    },
                    {
                        "ref": "reshape3",
                        "action": "core.transform.reshape",
                        "args": {"value": 3},
                        "depends_on": ["reshape.error"],
                    },
                ],
                "returns": "${{ ACTIONS.reshape2.result }}",
            }
        )
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        workflow = await service.create_workflow_from_external_definition(
            dsl.model_dump(mode="json")
        )
        stored_workflow = await service.get_workflow(WorkflowUUID.new(workflow.id))

        assert stored_workflow is not None

        actions_by_ref = {action.ref: action for action in stored_workflow.actions}
        assert actions_by_ref["reshape3"].upstream_edges == [
            {
                "source_id": str(actions_by_ref["reshape"].id),
                "source_type": "udf",
                "source_handle": "error",
            }
        ]

        round_tripped = await service.build_dsl_from_workflow(stored_workflow)
        reshape3 = next(
            action for action in round_tripped.actions if action.ref == "reshape3"
        )
        assert reshape3.depends_on == ["reshape.error"]


@pytest.mark.anyio
async def test_workflow_import_preserves_error_handler(test_role: Role) -> None:
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "error_handler_import",
                "description": "Workflow import with error handler",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "reshape",
                        "action": "core.transform.reshape",
                        "args": {"value": 1},
                    }
                ],
                "returns": "${{ ACTIONS.reshape.result }}",
                "error_handler": "notify_ops",
            }
        )
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        workflow = await service.create_workflow_from_external_definition(
            dsl.model_dump(mode="json")
        )
        stored_workflow = await service.get_workflow(WorkflowUUID.new(workflow.id))

        assert stored_workflow is not None
        assert stored_workflow.error_handler == "notify_ops"

        round_tripped = await service.build_dsl_from_workflow(stored_workflow)
        assert round_tripped.error_handler == "notify_ops"


@pytest.mark.anyio
async def test_workflow_import_applies_layout(test_role: Role):
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "layout_import",
                "description": "Workflow import with layout",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    }
                ],
                "returns": "${{ ACTIONS.entrypoint_1.result }}",
            }
        ),
        layout=WorkflowLayout(
            trigger=WorkflowLayoutPosition(x=12.0, y=24.0),
            viewport=WorkflowLayoutViewport(x=30.0, y=40.0, zoom=1.5),
            actions=[
                WorkflowLayoutActionPosition(ref="entrypoint_1", x=100.0, y=200.0)
            ],
        ),
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        workflow = await service.create_workflow_from_external_definition(
            dsl.model_dump(mode="json")
        )
        await service.session.refresh(workflow, ["actions"])

        assert workflow.trigger_position_x == 12.0
        assert workflow.trigger_position_y == 24.0
        assert workflow.viewport_x == 30.0
        assert workflow.viewport_y == 40.0
        assert workflow.viewport_zoom == 1.5
        assert workflow.actions is not None
        assert len(workflow.actions) == 1
        assert workflow.actions[0].position_x == 100.0
        assert workflow.actions[0].position_y == 200.0


@pytest.mark.anyio
async def test_workflow_import_prefers_explicit_layout_over_exported_layout(
    test_role: Role,
):
    dsl = ExternalWorkflowDefinition(
        definition=DSLInput(
            **{
                "title": "layout_override_import",
                "description": "Workflow import with explicit layout override",
                "entrypoint": {"expects": {}, "ref": None},
                "actions": [
                    {
                        "ref": "entrypoint_1",
                        "action": "core.transform.reshape",
                        "args": {"value": "ENTRYPOINT_1"},
                    }
                ],
                "returns": "${{ ACTIONS.entrypoint_1.result }}",
            }
        ),
        layout=WorkflowLayout(
            trigger=WorkflowLayoutPosition(x=12.0, y=24.0),
            viewport=WorkflowLayoutViewport(x=30.0, y=40.0, zoom=1.5),
            actions=[
                WorkflowLayoutActionPosition(ref="entrypoint_1", x=100.0, y=200.0)
            ],
        ),
    )

    async with WorkflowsManagementService.with_session(test_role) as service:
        workflow = await service.create_workflow_from_external_definition(
            dsl.model_dump(mode="json"),
            trigger_position=(1.0, 2.0),
            viewport=(3.0, 4.0, 0.75),
            action_positions={"entrypoint_1": (5.0, 6.0)},
        )
        await service.session.refresh(workflow, ["actions"])

        assert workflow.trigger_position_x == 1.0
        assert workflow.trigger_position_y == 2.0
        assert workflow.viewport_x == 3.0
        assert workflow.viewport_y == 4.0
        assert workflow.viewport_zoom == 0.75
        assert workflow.actions is not None
        assert len(workflow.actions) == 1
        assert workflow.actions[0].position_x == 5.0
        assert workflow.actions[0].position_y == 6.0
