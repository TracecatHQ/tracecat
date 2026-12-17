"""Tests for WorkflowImportService functionality."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import (
    Schedule,
    Workflow,
    WorkflowDefinition,
    WorkflowEvent,
    WorkflowTag,
    WorkflowTagLink,
)
from tracecat.dsl.common import DSLConfig, DSLEntrypoint, DSLInput
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.schemas import ActionStatement
from tracecat.expressions.expectations import ExpectedField
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.workflow.case_triggers.schemas import CaseTriggerConfig
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.events.schemas import WorkflowUpdatedEvent
from tracecat.workflow.management.layout import (
    WorkflowActionLayoutInput,
    auto_generate_layout,
)
from tracecat.workflow.store.import_service import WorkflowImportService
from tracecat.workflow.store.schemas import (
    RemoteCaseTrigger,
    RemoteWebhook,
    RemoteWorkflowDefinition,
    RemoteWorkflowSchedule,
    RemoteWorkflowTag,
)

pytestmark = [
    pytest.mark.usefixtures("db"),
    pytest.mark.usefixtures("registry_version_with_manifest"),
]


@pytest.fixture
async def import_service(
    session: AsyncSession, svc_role: Role
) -> WorkflowImportService:
    """Create a workflow import service instance for testing."""
    return WorkflowImportService(session=session, role=svc_role)


@pytest.fixture
def sample_dsl() -> DSLInput:
    """Create a sample DSL input for testing."""
    return DSLInput(
        title="Test Import Workflow",
        description="A workflow for testing import functionality",
        entrypoint=DSLEntrypoint(ref="test_action"),
        actions=[
            ActionStatement(
                ref="test_action",
                action="core.transform.transform",
                args={"value": "test_value", "format": "json"},
                description="Transforms test data",
                mask_output=True,
            ),
            ActionStatement(
                ref="second_action",
                action="core.http_request",
                args={"url": "https://example.com", "method": "GET"},
                description="Makes an HTTP request",
                depends_on=["test_action"],
            ),
        ],
        config=DSLConfig(timeout=300),
    )


@pytest.fixture
def remote_workflow_definition(sample_dsl: DSLInput) -> RemoteWorkflowDefinition:
    """Create a remote workflow definition for testing."""
    return RemoteWorkflowDefinition(
        id="wf_testworkflow001",
        alias="test-import-workflow",
        tags=[RemoteWorkflowTag(name="test"), RemoteWorkflowTag(name="import")],
        schedules=[
            RemoteWorkflowSchedule(
                status="online",
                cron="0 */6 * * *",
                timeout=300.0,
            )
        ],
        webhook=RemoteWebhook(
            methods=["POST", "PUT"], status="online", include_headers=True
        ),
        definition=sample_dsl,
    )


def test_remote_webhook_defaults_include_headers_false():
    """Store exports predating include_headers must import as False."""
    rw = RemoteWebhook.model_validate({"methods": ["POST"], "status": "online"})
    assert rw.include_headers is False


async def _publish_workflow(
    session: AsyncSession, workflow: Workflow, dsl: DSLInput
) -> None:
    definition = WorkflowDefinition(
        workspace_id=workflow.workspace_id,
        workflow_id=workflow.id,
        version=1,
        content=dsl.model_dump(exclude_unset=True),
    )
    session.add(definition)
    workflow.version = definition.version
    session.add(workflow)
    await session.commit()
    await session.refresh(workflow)


class TestWorkflowImportService:
    """Test WorkflowImportService functionality."""

    @pytest.mark.anyio
    async def test_import_single_new_workflow(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ):
        """Test importing a single new workflow with all components."""
        result = await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
            sync_schedules=True,
        )

        assert result.success is True
        assert result.workflows_found == 1
        assert result.workflows_imported == 1
        assert result.commit_sha == "abc123"
        assert len(result.diagnostics) == 0

        # Verify the workflow was created
        wf_id = WorkflowUUID.new("wf_testworkflow001")
        stmt = select(Workflow).where(Workflow.id == wf_id)
        result = await session.execute(stmt)
        workflow = result.scalars().first()
        assert workflow is not None
        assert workflow.title == "Test Import Workflow"
        assert workflow.description == "A workflow for testing import functionality"
        assert workflow.alias == "test-import-workflow"
        assert workflow.status == "offline"

        # Verify actions were created
        assert workflow.actions is not None
        assert len(workflow.actions) == 2

        # Actions don't have titles in the schema, check by type instead
        action_types = {action.type for action in workflow.actions}
        assert "core.transform.transform" in action_types
        assert "core.http_request" in action_types

        # Verify workflow graph metadata was initialized
        assert workflow.trigger_position_x == 0.0
        assert workflow.trigger_position_y == 0.0

        # Verify webhook was created
        assert workflow.webhook is not None
        webhook = workflow.webhook
        assert webhook.methods == ["POST", "PUT"]
        assert webhook.status == "online"
        assert webhook.include_headers is True

        # Verify workflow definition was created
        stmt = select(WorkflowDefinition).where(WorkflowDefinition.workflow_id == wf_id)
        result = await session.execute(stmt)
        definition = result.scalars().first()
        assert definition is not None
        assert definition.version == 1

        # Verify schedule was created
        stmt = select(Schedule).where(Schedule.workflow_id == wf_id)
        result = await session.execute(stmt)
        schedule = result.scalars().first()
        assert schedule is not None
        assert schedule.cron == "0 */6 * * *"
        assert schedule.every is None
        assert schedule.timeout == 300.0
        assert schedule.status == "online"

        # Verify tags were created
        stmt = select(WorkflowTagLink).where(WorkflowTagLink.workflow_id == wf_id)
        result = await session.execute(stmt)
        workflow_tags = result.scalars().all()
        assert len(workflow_tags) == 2

        # Get the actual tag names
        tag_ids = [wt.tag_id for wt in workflow_tags]
        stmt = select(WorkflowTag).where(WorkflowTag.id.in_(tag_ids))
        result = await session.execute(stmt)
        tags = result.scalars().all()
        tag_names = {tag.name for tag in tags}
        assert tag_names == {"test", "import"}

    @pytest.mark.anyio
    async def test_import_single_new_workflow_preserves_schedules_by_default(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ):
        """Test importing a workflow does not create schedules unless opted in."""
        result = await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
        )

        assert result.success is True

        wf_id = WorkflowUUID.new("wf_testworkflow001")
        stmt = select(Schedule).where(Schedule.workflow_id == wf_id)
        result = await session.execute(stmt)
        schedules = result.scalars().all()
        assert len(schedules) == 0

    @pytest.mark.anyio
    async def test_update_case_trigger_clears_existing_trigger_when_remote_block_missing(
        self,
        import_service: WorkflowImportService,
        sample_dsl: DSLInput,
    ) -> None:
        workflow = await import_service.wf_mgmt.create_db_workflow_from_dsl(
            sample_dsl, workflow_id=WorkflowUUID.new_uuid4()
        )
        await _publish_workflow(import_service.session, workflow, sample_dsl)
        case_trigger_service = CaseTriggersService(
            import_service.session, role=import_service.role
        )
        await case_trigger_service.upsert_case_trigger(
            WorkflowUUID.new(workflow.id),
            CaseTriggerConfig(
                status="online",
                event_types=[CaseEventType.CASE_CREATED],
                tag_filters=[],
            ),
        )

        await import_service._update_case_trigger(workflow, None)
        await import_service.session.refresh(workflow, ["case_trigger"])

        assert workflow.case_trigger is not None
        assert workflow.case_trigger.status == "offline"
        assert workflow.case_trigger.event_types == []
        assert workflow.case_trigger.tag_filters == []

    @pytest.mark.anyio
    async def test_update_case_trigger_clears_existing_trigger_from_inert_remote_block(
        self,
        import_service: WorkflowImportService,
        sample_dsl: DSLInput,
    ) -> None:
        workflow = await import_service.wf_mgmt.create_db_workflow_from_dsl(
            sample_dsl, workflow_id=WorkflowUUID.new_uuid4()
        )
        await _publish_workflow(import_service.session, workflow, sample_dsl)
        case_trigger_service = CaseTriggersService(
            import_service.session, role=import_service.role
        )
        await case_trigger_service.upsert_case_trigger(
            WorkflowUUID.new(workflow.id),
            CaseTriggerConfig(
                status="online",
                event_types=[CaseEventType.CASE_CREATED],
                tag_filters=[],
            ),
        )

        with patch(
            "tracecat.workflow.store.import_service.CaseTriggersService.sync_case_trigger",
            new_callable=AsyncMock,
        ) as mock_sync:
            await import_service._update_case_trigger(
                workflow,
                RemoteCaseTrigger(
                    status="offline",
                    event_types=[],
                    tag_filters=[],
                ),
            )

        mock_sync.assert_not_awaited()
        await import_service.session.refresh(workflow, ["case_trigger"])

        assert workflow.case_trigger is not None
        assert workflow.case_trigger.status == "offline"
        assert workflow.case_trigger.event_types == []
        assert workflow.case_trigger.tag_filters == []

    @pytest.mark.anyio
    async def test_update_case_trigger_uses_sync_path(
        self,
        import_service: WorkflowImportService,
        sample_dsl: DSLInput,
    ) -> None:
        workflow = await import_service.wf_mgmt.create_db_workflow_from_dsl(
            sample_dsl, workflow_id=WorkflowUUID.new_uuid4()
        )
        await _publish_workflow(import_service.session, workflow, sample_dsl)

        with patch(
            "tracecat.workflow.store.import_service.CaseTriggersService.sync_case_trigger",
            new_callable=AsyncMock,
        ) as mock_sync:
            await import_service._update_case_trigger(
                workflow,
                RemoteCaseTrigger(
                    status="online",
                    event_types=[CaseEventType.CASE_CREATED],
                    tag_filters=[],
                ),
            )

        mock_sync.assert_awaited_once()

    @pytest.mark.anyio
    async def test_import_workflow_overwrite_existing(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        sample_dsl: DSLInput,
        session: AsyncSession,
    ):
        """Test that existing workflows are overwritten with OVERWRITE strategy."""
        # First import
        await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
        )

        # Modify the remote workflow
        modified_dsl = sample_dsl.model_copy()
        modified_dsl.title = "Updated Import Workflow"
        modified_dsl.description = "Updated description"

        # Add a third action
        modified_dsl.actions.append(
            ActionStatement(
                ref="third_action",
                action="core.transform.reshape",
                args={"data": "new_data"},
                description="A third action",
                depends_on=["second_action"],
            )
        )

        modified_remote = remote_workflow_definition.model_copy()
        modified_remote.definition = modified_dsl
        modified_remote.alias = "updated-workflow"

        # Second import - should overwrite existing workflow
        result = await import_service.import_workflows_atomic(
            remote_workflows=[modified_remote],
            commit_sha="def456",
        )
        assert result.success is True
        assert result.workflows_imported == 1
        assert len(result.diagnostics) == 0

        # Verify the workflow was updated
        wf_id = WorkflowUUID.new("wf_testworkflow001")
        stmt = select(Workflow).where(Workflow.id == wf_id)
        result = await session.execute(stmt)
        workflow = result.scalars().first()
        assert workflow is not None
        assert workflow.title == "Updated Import Workflow"
        assert workflow.description == "Updated description"
        assert workflow.alias == "updated-workflow"

        # Verify actions were updated (old ones deleted, new ones created)
        assert workflow.actions is not None
        assert len(workflow.actions) == 3  # Now has 3 actions

        action_types = {action.type for action in workflow.actions}
        assert "core.transform.transform" in action_types
        assert "core.http_request" in action_types
        assert "core.transform.reshape" in action_types

        # Verify workflow graph metadata still initialized
        assert workflow.trigger_position_x == 0.0
        assert workflow.trigger_position_y == 0.0

        # Verify a new workflow definition version was created
        stmt = (
            select(WorkflowDefinition)
            .where(WorkflowDefinition.workflow_id == wf_id)
            .order_by(WorkflowDefinition.version.desc())
        )
        result = await session.execute(stmt)
        definitions = result.scalars().all()
        assert len(definitions) == 2  # Original + updated
        assert definitions[0].version == 2  # Latest version

    @pytest.mark.anyio
    async def test_import_workflow_overwrite_refreshes_runtime_metadata(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ) -> None:
        """Overwrite should refresh runtime-relevant draft workflow metadata."""
        initial_dsl = remote_workflow_definition.definition.model_copy(deep=True)
        initial_dsl.entrypoint = DSLEntrypoint(
            ref="test_action",
            expects={
                "old_input": ExpectedField(type="str", description="Old input"),
            },
        )
        initial_dsl.returns = "${{ ACTIONS.second_action.result }}"
        initial_dsl.config = DSLConfig(environment="default", timeout=300)
        initial_dsl.error_handler = "old_error_handler"

        initial_remote = remote_workflow_definition.model_copy(deep=True)
        initial_remote.definition = initial_dsl

        first_result = await import_service.import_workflows_atomic(
            remote_workflows=[initial_remote],
            commit_sha="abc123",
        )
        assert first_result.success is True

        updated_dsl = initial_dsl.model_copy(deep=True)
        updated_dsl.entrypoint = DSLEntrypoint(
            ref="second_action",
            expects={
                "new_input": ExpectedField(type="int", description="New input"),
            },
        )
        updated_dsl.returns = {"wrapped": "${{ ACTIONS.second_action.result }}"}
        updated_dsl.config = DSLConfig(environment="staging", timeout=900)
        updated_dsl.error_handler = "new_error_handler"

        updated_remote = remote_workflow_definition.model_copy(deep=True)
        updated_remote.definition = updated_dsl

        second_result = await import_service.import_workflows_atomic(
            remote_workflows=[updated_remote],
            commit_sha="def456",
        )
        assert second_result.success is True

        wf_id = WorkflowUUID.new("wf_testworkflow001")
        stmt = select(Workflow).where(Workflow.id == wf_id)
        result = await session.execute(stmt)
        workflow = result.scalars().first()
        assert workflow is not None

        assert workflow.expects == updated_dsl.entrypoint.model_dump().get("expects")
        assert workflow.returns == updated_dsl.returns
        assert workflow.config == updated_dsl.config.model_dump()
        assert workflow.error_handler == "new_error_handler"

        built_dsl = await import_service.wf_mgmt.build_dsl_from_workflow(workflow)
        assert built_dsl.entrypoint.expects == updated_dsl.entrypoint.expects
        assert built_dsl.returns == updated_dsl.returns
        assert built_dsl.config == updated_dsl.config
        assert built_dsl.error_handler == "new_error_handler"

    @pytest.mark.anyio
    async def test_create_actions_from_dsl(
        self,
        import_service: WorkflowImportService,
        sample_dsl: DSLInput,
    ):
        """Test the create_actions_from_dsl helper method."""
        # Create workflow first (actions require existing workflow due to FK constraint)
        workflow_id = WorkflowUUID.new("wf_testworkflowactions")
        base_dsl = DSLInput(
            title="Base Workflow",
            description="Workflow for testing actions",
            entrypoint=DSLEntrypoint(ref="placeholder"),
            actions=[
                ActionStatement(
                    ref="placeholder",
                    action="core.transform.transform",
                    args={"value": "placeholder"},
                    description="Placeholder",
                )
            ],
        )
        workflow = await import_service.wf_mgmt.create_db_workflow_from_dsl(
            base_dsl, workflow_id=workflow_id, commit=False
        )
        # Remove the placeholder actions created by create_db_workflow_from_dsl
        await import_service.session.refresh(workflow, ["actions"])
        for action in workflow.actions:
            await import_service.session.delete(action)
        await import_service.session.flush()

        # Now test creating actions from DSL
        actions = await import_service.wf_mgmt.create_actions_from_dsl(
            sample_dsl, workflow_id
        )

        assert len(actions) == 2

        # Verify first action
        action1 = actions[0]
        assert action1.description == "Transforms test data"
        assert action1.type == "core.transform.transform"
        assert action1.workflow_id == workflow_id
        assert action1.workspace_id == import_service.workspace_id

        # Verify inputs are YAML serialized
        import yaml

        inputs1 = yaml.safe_load(action1.inputs)
        assert inputs1 == {"value": "test_value", "format": "json"}

        # Verify control flow is properly set
        import json

        control_flow1 = (
            json.loads(action1.control_flow)
            if isinstance(action1.control_flow, str)
            else action1.control_flow
        )
        assert isinstance(control_flow1, dict)
        assert control_flow1["mask_output"] is True

        # Verify second action
        action2 = actions[1]
        assert action2.type == "core.http_request"
        inputs2 = yaml.safe_load(action2.inputs)
        assert inputs2 == {"url": "https://example.com", "method": "GET"}

    @pytest.mark.anyio
    async def test_import_runs_agent_catalog_correlation(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
    ):
        """Git-sync import routes the definition through catalog correlation.

        The remap logic itself is covered in test_workflow_management; here we
        verify _import_single_workflow (the create/update chokepoint) invokes
        it on the remote definition so synced workflows self-heal on pull. The
        downstream create/update is stubbed to isolate the wiring.
        """
        seen: dict[str, object] = {}

        async def fake_correlate(dsl):
            seen["dsl"] = dsl
            return dsl

        with (
            patch.object(
                import_service.wf_mgmt,
                "correlate_agent_catalog_ids",
                side_effect=fake_correlate,
            ) as correlate_mock,
            patch.object(import_service.wf_mgmt, "get_workflow", return_value=None),
            patch.object(
                import_service, "_create_new_workflow", new=AsyncMock()
            ) as create_mock,
        ):
            await import_service._import_single_workflow(remote_workflow_definition)

        correlate_mock.assert_awaited_once()
        assert seen["dsl"] is remote_workflow_definition.definition
        create_mock.assert_awaited_once()

    @pytest.mark.anyio
    async def test_schedule_handling_improvements(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ):
        """Test improved schedule data handling during workflow updates."""
        # First import with schedule
        result = await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
            sync_schedules=True,
        )
        assert result.success is True

        # Verify original schedule exists
        wf_id = WorkflowUUID.new("wf_testworkflow001")

        stmt = select(Schedule).where(Schedule.workflow_id == wf_id)
        result = await session.execute(stmt)
        schedules = result.scalars().all()
        assert len(schedules) == 1
        original_schedule = schedules[0]
        assert original_schedule.cron == "0 */6 * * *"

        # Update workflow with different schedule
        updated_remote = remote_workflow_definition.model_copy()
        updated_remote.schedules = [
            RemoteWorkflowSchedule(
                status="offline",
                cron="0 0 * * *",  # Daily instead of every 6 hours
                timeout=600.0,  # 10 minutes
            ),
            RemoteWorkflowSchedule(
                status="online",
                cron="0 12 * * *",  # Additional noon schedule
                timeout=300.0,
            ),
        ]

        # Update with OVERWRITE strategy
        result = await import_service.import_workflows_atomic(
            remote_workflows=[updated_remote],
            commit_sha="def456",
            sync_schedules=True,
        )
        assert result.success is True

        # Verify old schedule was replaced with new ones
        stmt = select(Schedule).where(Schedule.workflow_id == wf_id)
        result = await session.execute(stmt)
        new_schedules = result.scalars().all()
        assert len(new_schedules) == 2

        # Verify schedule details
        cron_expressions = {s.cron for s in new_schedules}
        assert cron_expressions == {"0 0 * * *", "0 12 * * *"}

        # Verify statuses
        schedule_statuses = {s.status for s in new_schedules}
        assert "online" in schedule_statuses

    @pytest.mark.anyio
    async def test_reimport_records_one_update_and_the_publish(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        sample_dsl: DSLInput,
        session: AsyncSession,
    ) -> None:
        """Schedule writes inside a sync update leave the event to the import."""
        result = await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
            sync_schedules=True,
        )
        assert result.success is True
        updated_remote = remote_workflow_definition.model_copy(
            update={
                "definition": sample_dsl.model_copy(update={"title": "Renamed"}),
                "schedules": [
                    RemoteWorkflowSchedule(status="online", cron="0 0 * * *")
                ],
            }
        )

        result = await import_service.import_workflows_atomic(
            remote_workflows=[updated_remote],
            commit_sha="def456",
            sync_schedules=True,
        )
        assert result.success is True

        wf_id = WorkflowUUID.new("wf_testworkflow001")
        events = (
            await session.scalars(
                select(WorkflowEvent)
                .where(WorkflowEvent.workflow_id == wf_id)
                .order_by(WorkflowEvent.seq)
            )
        ).all()
        assert [(event.type, event.data.get("version")) for event in events] == [
            (WorkflowEventType.WORKFLOW_CREATED, None),
            (WorkflowEventType.WORKFLOW_PUBLISHED, 1),
            (WorkflowEventType.WORKFLOW_UPDATED, None),
            (WorkflowEventType.WORKFLOW_PUBLISHED, 2),
        ]
        update = WorkflowUpdatedEvent.model_validate(events[2].data)
        assert update.metadata is not None
        assert update.metadata.new == {"title": "Renamed", "version": 2}
        assert update.metadata.old == {"title": "Test Import Workflow", "version": 1}
        assert {
            (change.old or {}).get("cron") or (change.new or {}).get("cron")
            for change in update.schedules
        } == {"0 */6 * * *", "0 0 * * *"}
        assert all(
            change.old is None or change.new is None for change in update.schedules
        )

    @pytest.mark.anyio
    async def test_import_validation_error(self):
        """Test that validation errors are properly reported."""
        # Create an invalid remote workflow - workflow ID doesn't follow pattern
        try:
            RemoteWorkflowDefinition(
                id="invalid-workflow",  # This should fail validation due to pattern mismatch
                definition=DSLInput(
                    title="Valid Title",
                    description="Valid description",
                    entrypoint=DSLEntrypoint(ref="test_action"),
                    actions=[
                        ActionStatement(
                            ref="test_action",
                            action="core.transform.transform",
                            args={"value": "test"},
                            description="Test action",
                        )
                    ],
                ),
            )
            # If we get here, the validation didn't work as expected
            raise AssertionError("Expected validation error for invalid workflow ID")
        except Exception as e:
            # This is expected - the ID pattern validation should fail
            assert "String should match pattern" in str(e)

    @pytest.mark.anyio
    async def test_validate_rejects_unpersistable_control_flow(
        self, import_service: WorkflowImportService, sample_dsl: DSLInput
    ):
        sample_dsl.actions[0].run_if = "${{ " + " && ".join(["True"] * 250) + " }}"
        remote = RemoteWorkflowDefinition(
            id="wf_testworkflow001", definition=sample_dsl
        )

        [diagnostic] = await import_service._validate_single_workflow(remote)

        assert diagnostic.error_type == "validation"
        assert "'test_action'" in diagnostic.message
        assert diagnostic.details["validation_errors"][0]["loc"] == ["run_if"]

    @pytest.mark.anyio
    async def test_import_transaction_rollback_on_failure(
        self, import_service: WorkflowImportService, session: AsyncSession
    ):
        """Test that failed imports rollback all changes atomically."""
        # Create one valid workflow and one with cross-workflow validation error
        valid_dsl = DSLInput(
            title="Valid Workflow",
            description="This should not be imported",
            entrypoint=DSLEntrypoint(ref="valid_action"),
            actions=[
                ActionStatement(
                    ref="valid_action",
                    action="core.transform.transform",
                    args={"value": "valid_data"},
                    description="Valid action",
                )
            ],
        )

        invalid_dsl = DSLInput(
            title="Invalid Workflow",
            description="References missing workflow",
            entrypoint=DSLEntrypoint(ref="invalid_action"),
            actions=[
                ActionStatement(
                    ref="invalid_action",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={"workflow_alias": "missing-workflow"},
                    description="Invalid action",
                )
            ],
        )

        valid_remote = RemoteWorkflowDefinition(
            id="wf_valid001",
            alias="valid-workflow",
            definition=valid_dsl,
        )

        invalid_remote = RemoteWorkflowDefinition(
            id="wf_invalid001",
            alias="invalid-workflow",
            definition=invalid_dsl,
        )

        # Import should fail due to validation error
        result = await import_service.import_workflows_atomic(
            remote_workflows=[valid_remote, invalid_remote],
            commit_sha="abc123",
        )

        assert result.success is False
        assert result.workflows_imported == 0
        assert len(result.diagnostics) == 1

        # Verify NO workflows were imported (atomic rollback)
        stmt = select(Workflow).where(
            Workflow.workspace_id == import_service.workspace_id
        )
        result = await session.execute(stmt)
        workflows = result.scalars().all()
        assert len(workflows) == 0  # Nothing should be imported

    @pytest.mark.anyio
    async def test_import_multiple_workflows_atomic(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ):
        """Test that multiple workflows are imported atomically."""
        # Create a second remote workflow
        second_dsl = DSLInput(
            title="Second Workflow",
            description="Another test workflow",
            entrypoint=DSLEntrypoint(ref="action1"),
            actions=[
                ActionStatement(
                    ref="action1",
                    action="core.transform.transform",
                    args={"value": "second_value"},
                    description="Second action",
                )
            ],
        )

        second_remote = RemoteWorkflowDefinition(
            id="wf_testworkflow002",
            definition=second_dsl,
        )

        # Import both workflows
        result = await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition, second_remote],
            commit_sha="abc123",
        )

        assert result.success is True
        assert result.workflows_found == 2
        assert result.workflows_imported == 2

        # Verify both workflows exist
        wf1_id = WorkflowUUID.new("wf_testworkflow001")
        wf2_id = WorkflowUUID.new("wf_testworkflow002")

        stmt1 = select(Workflow).where(Workflow.id == wf1_id)
        result1 = await session.execute(stmt1)
        workflow1 = result1.scalars().first()
        stmt2 = select(Workflow).where(Workflow.id == wf2_id)
        result2 = await session.execute(stmt2)
        workflow2 = result2.scalars().first()

        assert workflow1 is not None
        assert workflow2 is not None
        assert workflow1.title == "Test Import Workflow"
        assert workflow2.title == "Second Workflow"

    @pytest.mark.anyio
    async def test_tag_creation_and_reuse(
        self,
        import_service: WorkflowImportService,
        remote_workflow_definition: RemoteWorkflowDefinition,
        session: AsyncSession,
    ):
        """Test that tags are created once and reused across workflows."""
        # Import first workflow with tags
        await import_service.import_workflows_atomic(
            remote_workflows=[remote_workflow_definition],
            commit_sha="abc123",
        )

        # Create second workflow with overlapping tags
        second_remote = remote_workflow_definition.model_copy()
        second_remote.id = "wf_testworkflow002"
        second_remote.alias = (
            "second-workflow"  # Different alias to avoid unique constraint violation
        )
        second_remote.definition = second_remote.definition.model_copy()
        second_remote.definition.title = "Second Workflow"
        second_remote.tags = [
            RemoteWorkflowTag(name="test"),  # Reuse existing tag
            RemoteWorkflowTag(name="second"),  # New tag
        ]

        await import_service.import_workflows_atomic(
            remote_workflows=[second_remote],
            commit_sha="def456",
        )

        # Verify tags in database
        stmt = select(WorkflowTag).where(
            WorkflowTag.workspace_id == import_service.workspace_id
        )
        result = await session.execute(stmt)
        tags = result.scalars().all()

        tag_names = {tag.name for tag in tags}
        assert tag_names == {"test", "import", "second"}  # 3 unique tags total

        # Verify "test" tag is shared between workflows
        test_tags = [tag for tag in tags if tag.name == "test"]
        assert len(test_tags) == 1  # Only one "test" tag should exist

        # Verify both workflows use the same "test" tag
        stmt = select(WorkflowTagLink).where(WorkflowTagLink.tag_id == test_tags[0].id)
        result = await session.execute(stmt)
        workflow_tags = result.scalars().all()
        assert len(workflow_tags) == 2  # Both workflows should use this tag

    @pytest.mark.anyio
    async def test_cross_workflow_integrity_valid_alias_in_batch(
        self, import_service: WorkflowImportService
    ):
        """Test cross-workflow validation with valid alias reference within import batch."""
        # Create parent workflow that references child workflow by alias
        parent_dsl = DSLInput(
            title="Parent Workflow",
            description="Calls child workflow",
            entrypoint=DSLEntrypoint(ref="call_child"),
            actions=[
                ActionStatement(
                    ref="call_child",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={"workflow_alias": "child-workflow"},
                    description="Call child workflow",
                )
            ],
        )

        # Create child workflow with matching alias
        child_dsl = DSLInput(
            title="Child Workflow",
            description="Child workflow to be called",
            entrypoint=DSLEntrypoint(ref="child_action"),
            actions=[
                ActionStatement(
                    ref="child_action",
                    action="core.transform.transform",
                    args={"value": "child_data"},
                    description="Child action",
                )
            ],
        )

        parent_remote = RemoteWorkflowDefinition(
            id="wf_parent001",
            alias="parent-workflow",
            definition=parent_dsl,
        )

        child_remote = RemoteWorkflowDefinition(
            id="wf_child001",
            alias="child-workflow",  # This alias matches the reference
            definition=child_dsl,
        )

        # Import both workflows - should succeed due to alias resolution within batch
        result = await import_service.import_workflows_atomic(
            remote_workflows=[parent_remote, child_remote],
            commit_sha="abc123",
        )

        assert result.success is True
        assert result.workflows_imported == 2
        assert len(result.diagnostics) == 0

    @pytest.mark.anyio
    async def test_cross_workflow_integrity_invalid_alias(
        self, import_service: WorkflowImportService
    ):
        """Test cross-workflow validation with invalid alias reference."""
        # Create workflow that references non-existent alias
        parent_dsl = DSLInput(
            title="Parent Workflow",
            description="Calls non-existent child",
            entrypoint=DSLEntrypoint(ref="call_missing"),
            actions=[
                ActionStatement(
                    ref="call_missing",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={"workflow_alias": "non-existent-workflow"},
                    description="Call missing workflow",
                )
            ],
        )

        parent_remote = RemoteWorkflowDefinition(
            id="wf_parent001",
            alias="parent-workflow",
            definition=parent_dsl,
        )

        # Import should fail due to invalid alias reference
        result = await import_service.import_workflows_atomic(
            remote_workflows=[parent_remote],
            commit_sha="abc123",
        )

        assert result.success is False
        assert result.workflows_imported == 0
        assert len(result.diagnostics) == 1

        diagnostic = result.diagnostics[0]
        assert diagnostic.error_type == "validation"
        assert "non-existent-workflow" in diagnostic.message
        assert "Unknown workflow alias" in diagnostic.message
        assert diagnostic.details["workflow_alias"] == "non-existent-workflow"
        assert diagnostic.details["action_ref"] == "call_missing"

    @pytest.mark.anyio
    async def test_cross_workflow_integrity_valid_existing_alias(
        self, import_service: WorkflowImportService
    ):
        """Test cross-workflow validation with valid alias from existing workflow."""
        # First, create an existing workflow in the database
        existing_dsl = DSLInput(
            title="Existing Workflow",
            description="Pre-existing workflow",
            entrypoint=DSLEntrypoint(ref="existing_action"),
            actions=[
                ActionStatement(
                    ref="existing_action",
                    action="core.transform.transform",
                    args={"value": "existing_data"},
                    description="Existing action",
                )
            ],
        )

        existing_remote = RemoteWorkflowDefinition(
            id="wf_existing001",
            alias="existing-workflow",
            definition=existing_dsl,
        )

        # Import the existing workflow first
        await import_service.import_workflows_atomic(
            remote_workflows=[existing_remote],
            commit_sha="setup123",
        )

        # Now create a new workflow that references the existing one
        new_dsl = DSLInput(
            title="New Workflow",
            description="References existing workflow",
            entrypoint=DSLEntrypoint(ref="call_existing"),
            actions=[
                ActionStatement(
                    ref="call_existing",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={"workflow_alias": "existing-workflow"},
                    description="Call existing workflow",
                )
            ],
        )

        new_remote = RemoteWorkflowDefinition(
            id="wf_new001",
            alias="new-workflow",
            definition=new_dsl,
        )

        # Import new workflow - should succeed due to existing alias
        result = await import_service.import_workflows_atomic(
            remote_workflows=[new_remote],
            commit_sha="abc123",
        )

        assert result.success is True
        assert result.workflows_imported == 1
        assert len(result.diagnostics) == 0

    @pytest.mark.anyio
    async def test_cross_workflow_integrity_workflow_id_skipped(
        self, import_service: WorkflowImportService
    ):
        """Test that workflows using workflow_id instead of alias are not validated."""
        # Create workflow that uses workflow_id (should skip validation)
        parent_dsl = DSLInput(
            title="Parent Workflow",
            description="Uses workflow_id reference",
            entrypoint=DSLEntrypoint(ref="call_by_id"),
            actions=[
                ActionStatement(
                    ref="call_by_id",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={"workflow_id": "wf_someworkflow123"},  # Uses ID, not alias
                    description="Call by workflow ID",
                )
            ],
        )

        parent_remote = RemoteWorkflowDefinition(
            id="wf_parent001",
            alias="parent-workflow",
            definition=parent_dsl,
        )

        # Import should succeed because we skip validation for workflow_id
        result = await import_service.import_workflows_atomic(
            remote_workflows=[parent_remote],
            commit_sha="abc123",
        )

        assert result.success is True
        assert result.workflows_imported == 1
        assert len(result.diagnostics) == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "alias",
    [
        ["synthetic-private-alias"],
        {"name": "synthetic-private-alias"},
        42,
        True,
        [],
        {},
    ],
)
async def test_malformed_child_alias_is_sanitized_validation_diagnostic(
    import_service, sample_dsl, monkeypatch, alias
):
    action = sample_dsl.actions[0].model_copy(
        update={
            "action": PlatformAction.CHILD_WORKFLOW_EXECUTE,
            "args": {"workflow_alias": alias},
        }
    )
    definition = sample_dsl.model_copy(update={"actions": [action]})
    remote = RemoteWorkflowDefinition(
        id="wf_parent001", alias="parent-workflow", definition=definition
    )
    resolve = AsyncMock()
    monkeypatch.setattr(import_service.wf_mgmt, "resolve_workflow_alias", resolve)
    diagnostics = await import_service._validate_cross_workflow_integrity([remote])
    assert len(diagnostics) == 1
    diagnostic = diagnostics[0]
    assert diagnostic.error_type == "validation"
    assert diagnostic.message == "Child workflow alias must be a string"
    assert diagnostic.details == {"action_ref": action.ref}
    assert "synthetic-private-alias" not in str(diagnostic)
    resolve.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_state", ["missing_system_resources", "stale_edges"])
async def test_legacy_workflow_import_stays_in_caller_transaction(
    import_service: WorkflowImportService,
    remote_workflow_definition: RemoteWorkflowDefinition,
    session: AsyncSession,
    legacy_state: str,
) -> None:
    remote = remote_workflow_definition
    await import_service.import_workflows([remote], sync_schedules=False)
    await session.commit()
    workflow_id = WorkflowUUID.new(remote.id)
    workflow = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert workflow is not None
    original_title, original_alias = workflow.title, workflow.alias
    if legacy_state == "missing_system_resources":
        assert workflow.webhook is not None
        assert workflow.case_trigger is not None
        await session.delete(workflow.webhook)
        await session.delete(workflow.case_trigger)
    else:
        workflow.actions[0].upstream_edges = [
            {"source_id": "missing-action", "source_type": "udf"}
        ]
    await session.commit()
    session.expire_all()
    modified = remote.model_copy(deep=True)
    modified.alias = "changed-alias"
    modified.definition.title = "Changed title"

    with pytest.raises(RuntimeError, match="Failure before receipt"):
        async with session.begin_nested():
            # Represents a non-workflow resource flushed before workflow import.
            session.add(
                WorkflowTag(
                    workspace_id=import_service.workspace_id,
                    name="uncommitted-tag",
                    ref="uncommitted_tag",
                )
            )
            await session.flush()
            await import_service.import_workflows([modified], sync_schedules=False)
            normalized = await import_service.wf_mgmt.get_workflow(
                workflow_id, normalize=False
            )
            assert normalized is not None
            assert normalized.webhook is not None
            assert normalized.case_trigger is not None
            raise RuntimeError("Failure before receipt")
    await session.rollback()
    restored = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert restored is not None
    assert (restored.title, restored.alias) == (original_title, original_alias)
    if legacy_state == "missing_system_resources":
        assert restored.webhook is None
        assert restored.case_trigger is None
    else:
        assert any(
            edge.get("source_id") == "missing-action"
            for action in restored.actions
            for edge in action.upstream_edges
        )
    assert (
        await session.scalar(
            select(WorkflowTag).where(
                WorkflowTag.workspace_id == import_service.workspace_id,
                WorkflowTag.name == "uncommitted-tag",
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_import_new_workflow_generates_non_overlapping_layout(
    import_service: WorkflowImportService,
    session: AsyncSession,
) -> None:
    """Importing a new workflow via Git sync lays out actions without stacking at (0, 0)."""
    dsl = DSLInput(
        title="Branching Sync Workflow",
        description="Tests auto-layout on new workflow import",
        entrypoint=DSLEntrypoint(ref="fetch_alert"),
        actions=[
            ActionStatement(
                ref="fetch_alert",
                action="core.transform.transform",
                args={"value": "ok", "format": "json"},
            ),
            ActionStatement(
                ref="enrich_success",
                action="core.transform.transform",
                args={"value": "ok", "format": "json"},
                depends_on=["fetch_alert"],
            ),
            ActionStatement(
                ref="handle_error",
                action="core.transform.transform",
                args={"value": "err", "format": "json"},
                depends_on=["fetch_alert.error"],
            ),
            ActionStatement(
                ref="notify_soc",
                action="core.transform.transform",
                args={"value": "done", "format": "json"},
                depends_on=["enrich_success", "handle_error"],
            ),
        ],
    )
    remote = RemoteWorkflowDefinition(
        id="wf_layoutnew001",
        alias="branching-sync-workflow",
        definition=dsl,
    )

    await import_service.import_workflows([remote], sync_schedules=False)
    await session.commit()

    workflow = await import_service.wf_mgmt.get_workflow(
        WorkflowUUID.new(remote.id), normalize=False
    )
    assert workflow is not None

    expected = auto_generate_layout(
        [
            WorkflowActionLayoutInput(ref=a.ref, depends_on=list(a.depends_on))
            for a in dsl.actions
        ]
    )
    expected_by_ref = {
        item["ref"]: (item["x"], item["y"]) for item in expected["actions"]
    }
    actual_by_ref = {
        action.ref: (action.position_x, action.position_y)
        for action in workflow.actions
    }

    assert (workflow.trigger_position_x, workflow.trigger_position_y) == (
        expected["trigger"]["x"],
        expected["trigger"]["y"],
    )
    assert actual_by_ref == expected_by_ref
    assert len(set(actual_by_ref.values())) == len(dsl.actions)
    assert (0.0, 0.0) not in actual_by_ref.values()


@pytest.mark.anyio
async def test_import_update_preserves_saved_positions_when_graph_unchanged(
    import_service: WorkflowImportService,
    remote_workflow_definition: RemoteWorkflowDefinition,
    session: AsyncSession,
) -> None:
    """Re-importing a workflow with unchanged graph shape preserves manual canvas positions."""
    await import_service.import_workflows(
        [remote_workflow_definition], sync_schedules=False
    )
    await session.commit()

    workflow_id = WorkflowUUID.new(remote_workflow_definition.id)
    workflow = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert workflow is not None

    custom_positions = {
        "test_action": (120.0, 510.0),
        "second_action": (240.0, 820.0),
    }
    workflow.trigger_position_x = 75.0
    workflow.trigger_position_y = -40.0
    for action in workflow.actions:
        action.position_x, action.position_y = custom_positions[action.ref]
    await session.commit()
    session.expire_all()

    updated = remote_workflow_definition.model_copy(deep=True)
    updated.definition.actions[0].description = "Updated description only"
    updated.definition.actions[0].args = {
        **updated.definition.actions[0].args,
        "value": "updated_value",
    }
    updated.definition.actions[1].depends_on = ["test_action.success"]

    await import_service.import_workflows([updated], sync_schedules=False)
    await session.commit()

    refreshed = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert refreshed is not None
    assert (refreshed.trigger_position_x, refreshed.trigger_position_y) == (75.0, -40.0)
    assert {
        action.ref: (action.position_x, action.position_y)
        for action in refreshed.actions
    } == custom_positions


@pytest.mark.anyio
async def test_import_update_relayouts_when_graph_changes(
    import_service: WorkflowImportService,
    remote_workflow_definition: RemoteWorkflowDefinition,
    session: AsyncSession,
) -> None:
    """Re-importing a workflow that adds an action re-runs auto-layout."""
    await import_service.import_workflows(
        [remote_workflow_definition], sync_schedules=False
    )
    await session.commit()

    workflow_id = WorkflowUUID.new(remote_workflow_definition.id)
    workflow = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert workflow is not None
    workflow.trigger_position_x = 75.0
    workflow.trigger_position_y = -40.0
    for idx, action in enumerate(workflow.actions, start=1):
        action.position_x = idx * 100.0
        action.position_y = idx * 500.0
    await session.commit()
    session.expire_all()

    updated = remote_workflow_definition.model_copy(deep=True)
    updated.definition.actions.append(
        ActionStatement(
            ref="third_action",
            action="core.transform.transform",
            args={"value": "third", "format": "json"},
            depends_on=["second_action"],
        )
    )

    await import_service.import_workflows([updated], sync_schedules=False)
    await session.commit()

    refreshed = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert refreshed is not None
    expected = auto_generate_layout(
        [
            WorkflowActionLayoutInput(ref=a.ref, depends_on=list(a.depends_on))
            for a in updated.definition.actions
        ]
    )
    assert (refreshed.trigger_position_x, refreshed.trigger_position_y) == (
        expected["trigger"]["x"],
        expected["trigger"]["y"],
    )
    assert {
        action.ref: (action.position_x, action.position_y)
        for action in refreshed.actions
    } == {item["ref"]: (item["x"], item["y"]) for item in expected["actions"]}


@pytest.mark.anyio
async def test_import_update_self_heals_piled_zero_positions(
    import_service: WorkflowImportService,
    remote_workflow_definition: RemoteWorkflowDefinition,
    session: AsyncSession,
) -> None:
    """Existing workflows with all actions piled at (0, 0) get auto-laid out on update."""
    await import_service.import_workflows(
        [remote_workflow_definition], sync_schedules=False
    )
    await session.commit()

    workflow_id = WorkflowUUID.new(remote_workflow_definition.id)
    workflow = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert workflow is not None
    for action in workflow.actions:
        action.position_x = 0.0
        action.position_y = 0.0
    await session.commit()
    session.expire_all()

    updated = remote_workflow_definition.model_copy(deep=True)
    updated.definition.actions[0].description = "Self-heal piled nodes"

    await import_service.import_workflows([updated], sync_schedules=False)
    await session.commit()

    refreshed = await import_service.wf_mgmt.get_workflow(workflow_id, normalize=False)
    assert refreshed is not None
    expected = auto_generate_layout(
        [
            WorkflowActionLayoutInput(ref=a.ref, depends_on=list(a.depends_on))
            for a in updated.definition.actions
        ]
    )
    assert {
        action.ref: (action.position_x, action.position_y)
        for action in refreshed.actions
    } == {item["ref"]: (item["x"], item["y"]) for item in expected["actions"]}
    assert (0.0, 0.0) not in {
        (action.position_x, action.position_y) for action in refreshed.actions
    }
