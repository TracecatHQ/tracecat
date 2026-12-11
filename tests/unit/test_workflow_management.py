import contextlib
import json
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from tracecat import config
from tracecat.auth.types import Role
from tracecat.db.models import Action, Workflow, WorkflowDefinition
from tracecat.dsl.common import DSLInput
from tracecat.dsl.enums import JoinStrategy
from tracecat.dsl.schemas import ActionRetryPolicy, ActionStatement
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.expressions.expectations import ExpectedField
from tracecat.feature_flags import FeatureFlag
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.mcp.schemas import WorkflowEditDocument
from tracecat.registry.lock.types import RegistryLock
from tracecat.workflow.actions.schemas import ActionControlFlow
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.management import management
from tracecat.workflow.management.draft import (
    WorkflowEditError,
    _raise_if_alias_taken,
    build_workflow_edit_document,
    validate_workflow_edit_document,
)
from tracecat.workflow.management.management import WorkflowsManagementService


@pytest.fixture(autouse=True)
def no_managed_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests use a fake session that cannot answer managed lookups."""
    monkeypatch.setattr(
        "tracecat.workflow.management.management.ensure_unmanaged",
        AsyncMock(return_value=None),
    )
    # Workflow events read and write the database; test_workflow_events covers them.
    monkeypatch.setattr(
        WorkflowEventsService,
        "recording_update",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )


class _ScalarResult:
    def __init__(self, value: Any):
        self.value = value

    def scalar_one_or_none(self) -> Any:
        return self.value


class _FakeSession:
    def __init__(self, *, graph_version: int, actions: list[Action]):
        self._graph_version = graph_version
        self._actions = actions
        self.execute_count = 0

    async def execute(self, _statement: Any) -> _ScalarResult:
        self.execute_count += 1
        if self.execute_count == 1:
            return _ScalarResult(self._graph_version)
        return _ScalarResult(None)

    async def flush(self) -> None:
        return None

    async def refresh(
        self, instance: Any, attribute_names: list[str] | None = None
    ) -> None:
        if (
            isinstance(instance, Workflow)
            and attribute_names
            and "actions" in attribute_names
        ):
            instance.actions = self._actions


class _FakeWorkflowGraphService:
    def __init__(self, _session: Any, *, role: Role):
        self.role = role

    async def apply_operations_to_locked_workflow(
        self, *_args: Any, **_kwargs: Any
    ) -> None:
        return None


def test_workflow_fields_from_dsl_serializes_expected_fields() -> None:
    dsl = DSLInput(
        **{
            "title": "Workflow with expects",
            "description": "Ensures expects can be written to JSONB columns",
            "entrypoint": {
                "ref": "start",
                "expects": {
                    "report_url": ExpectedField(type="str", optional=True),
                    "report_text": ExpectedField(type="str", optional=True),
                },
            },
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )

    fields = WorkflowsManagementService._workflow_fields_from_dsl(dsl)

    assert fields["expects"] == {
        "report_url": {
            "type": "str",
            "description": None,
            "enum": None,
            "optional": True,
        },
        "report_text": {
            "type": "str",
            "description": None,
            "enum": None,
            "optional": True,
        },
    }
    json.dumps(fields["expects"])


@pytest.mark.anyio
async def test_restore_workflow_definition_serializes_expected_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    workflow_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        scopes=frozenset({"*"}),
    )
    workflow = Workflow(
        id=workflow_id,
        workspace_id=workspace_id,
        title="Current workflow",
        description="Current description",
        expects={},
        expects_order=None,
        config={},
        graph_version=1,
        version=1,
    )
    definition = WorkflowDefinition(
        workspace_id=workspace_id,
        workflow_id=workflow_id,
        version=2,
        alias="restored-alias",
        registry_lock=None,
        content={
            "title": "Restored workflow",
            "description": "Restored description",
            "entrypoint": {
                "ref": "start",
                "expects": {
                    "report_url": {"type": "str", "optional": True},
                    "report_text": {"type": "str", "optional": True},
                },
            },
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        },
    )
    actions = [
        Action(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            workflow_id=workflow_id,
            type="core.transform.reshape",
            title="start",
            description="",
            inputs="",
            control_flow={},
        )
    ]
    fake_session = _FakeSession(graph_version=workflow.graph_version, actions=actions)
    service = WorkflowsManagementService(cast(Any, fake_session), role=role)

    async def create_actions_from_dsl(
        self: WorkflowsManagementService,
        dsl: DSLInput,
        workflow_id: uuid.UUID,
    ) -> None:
        return None

    monkeypatch.setattr(
        WorkflowsManagementService,
        "create_actions_from_dsl",
        create_actions_from_dsl,
    )
    monkeypatch.setattr(management, "WorkflowGraphService", _FakeWorkflowGraphService)

    restored = await service.restore_workflow_definition(workflow, definition)

    assert restored.expects == {
        "report_url": {
            "type": "str",
            "description": None,
            "enum": None,
            "optional": True,
        },
        "report_text": {
            "type": "str",
            "description": None,
            "enum": None,
            "optional": True,
        },
    }
    json.dumps(restored.expects)


class _FakeCatalogService:
    """Stub catalog service returning a fixed (provider, name) -> id map."""

    def __init__(
        self,
        *,
        session: Any = None,
        mapping: dict[tuple[str, str], uuid.UUID] | None = None,
        enabled_ids: set[uuid.UUID] | None = None,
    ):
        self._mapping = mapping or {}
        # Incoming catalog_ids treated as already visible+enabled locally.
        self._enabled_ids = enabled_ids or set()
        self.calls: list[tuple[str, str]] = []
        self.enabled_calls: list[uuid.UUID] = []

    async def resolve_catalog_id_by_model(
        self,
        *,
        org_id: uuid.UUID,
        model_provider: str,
        model_name: str,
        workspace_id: uuid.UUID | None = None,
    ) -> uuid.UUID | None:
        self.calls.append((model_provider, model_name))
        return self._mapping.get((model_provider, model_name))

    async def is_catalog_id_enabled(
        self,
        *,
        org_id: uuid.UUID,
        catalog_id: uuid.UUID,
        workspace_id: uuid.UUID | None = None,
    ) -> bool:
        self.enabled_calls.append(catalog_id)
        return catalog_id in self._enabled_ids


def _agent_dsl(args: dict[str, Any], *, action: str = "ai.agent") -> DSLInput:
    return DSLInput(
        **{
            "title": "agent wf",
            "description": "",
            "entrypoint": {"ref": "agent", "expects": {}},
            "actions": [
                {
                    "ref": "agent",
                    "action": action,
                    "args": args,
                }
            ],
        }
    )


def _service(role: Role) -> WorkflowsManagementService:
    return WorkflowsManagementService(cast(Any, object()), role=role)


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        scopes=frozenset({"*"}),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "flat"),
    [
        pytest.param("ai.agent", False, id="nested_model"),
        pytest.param("ai.agent", True, id="flat_fields"),
        pytest.param("ai.action", False, id="ai_action"),
    ],
)
async def test_correlate_agent_catalog_ids_rewrites_catalog_id(
    monkeypatch: pytest.MonkeyPatch, action: str, flat: bool
) -> None:
    """``ai.agent`` and ``ai.action`` catalog_ids are remapped in nested and flat form."""
    old_id = uuid.uuid4()
    local_id = uuid.uuid4()
    fake = _FakeCatalogService(mapping={("anthropic", "claude-opus-4-8"): local_id})
    monkeypatch.setattr(management, "AgentCatalogService", lambda session: fake)
    model = {
        "model_name": "claude-opus-4-8",
        "model_provider": "anthropic",
        "catalog_id": str(old_id),
    }
    args = (
        {"user_prompt": "hi", **model}
        if flat
        else {"user_prompt": "hi", "model": model}
    )
    dsl = _agent_dsl(args, action=action)

    out = await _service(_role()).correlate_agent_catalog_ids(dsl)

    selection = out.actions[0].args if flat else out.actions[0].args["model"]
    assert selection["catalog_id"] == str(local_id)
    assert fake.calls == [("anthropic", "claude-opus-4-8")]


@pytest.mark.anyio
async def test_external_import_publishes_before_online_case_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    registry_lock = {
        "origins": {"tracecat_registry": "test-version"},
        "actions": {"core.transform.reshape": "tracecat_registry"},
        "origin_fingerprints": {},
    }
    workflow = SimpleNamespace(
        id=uuid.uuid4(),
        version=None,
        alias="imported-case-trigger",
        registry_lock=registry_lock,
    )
    session = SimpleNamespace(
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    service = WorkflowsManagementService(cast(Any, session), role=role)
    dsl = DSLInput(
        **{
            "title": "online case trigger import",
            "description": "",
            "entrypoint": {"ref": "start", "expects": {}},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    definition_calls: list[dict[str, Any]] = []
    case_trigger_calls: list[dict[str, Any]] = []

    class FakeWorkflowDefinitionsService:
        def __init__(self, session: Any, role: Role) -> None:
            self.session = session
            self.role = role

        async def create_initial_workflow_definition(
            self,
            workflow_id: uuid.UUID,
            dsl: DSLInput,
            *,
            alias: str | None = None,
            registry_lock: RegistryLock | None = None,
            commit: bool = True,
        ) -> SimpleNamespace:
            definition_calls.append(
                {
                    "workflow_id": workflow_id,
                    "dsl": dsl,
                    "alias": alias,
                    "registry_lock": registry_lock,
                    "commit": commit,
                }
            )
            return SimpleNamespace(version=1)

    class FakeCaseTriggersService:
        def __init__(self, session: Any, role: Role) -> None:
            self.session = session
            self.role = role

        async def upsert_case_trigger(
            self,
            workflow_id: uuid.UUID,
            params: Any,
            *,
            create_missing_tags: bool = False,
            commit: bool = True,
        ) -> None:
            case_trigger_calls.append(
                {
                    "workflow_id": workflow_id,
                    "params": params,
                    "create_missing_tags": create_missing_tags,
                    "commit": commit,
                }
            )

    monkeypatch.setattr(
        service,
        "create_db_workflow_from_dsl",
        AsyncMock(return_value=workflow),
    )
    monkeypatch.setattr(
        service,
        "correlate_agent_catalog_ids",
        AsyncMock(return_value=dsl),
    )
    monkeypatch.setattr(
        management,
        "WorkflowDefinitionsService",
        FakeWorkflowDefinitionsService,
    )
    monkeypatch.setattr(management, "CaseTriggersService", FakeCaseTriggersService)

    imported = await service.create_workflow_from_external_definition(
        {
            "definition": dsl.model_dump(mode="json"),
            "case_trigger": {
                "status": "online",
                "event_types": ["case_created"],
                "tag_filters": ["phishing"],
            },
        }
    )

    assert imported is workflow
    assert workflow.version == 1
    assert definition_calls == [
        {
            "workflow_id": workflow.id,
            "dsl": dsl,
            "alias": "imported-case-trigger",
            "registry_lock": RegistryLock.model_validate(registry_lock),
            "commit": False,
        }
    ]
    session.add.assert_called_once_with(workflow)
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.refresh.assert_awaited_once_with(workflow)
    assert len(case_trigger_calls) == 1
    assert case_trigger_calls[0]["workflow_id"] == workflow.id
    assert case_trigger_calls[0]["params"].status == "online"
    assert case_trigger_calls[0]["params"].event_types == ["case_created"]
    assert case_trigger_calls[0]["params"].tag_filters == ["phishing"]
    assert case_trigger_calls[0]["create_missing_tags"] is True
    assert case_trigger_calls[0]["commit"] is False


def _edit_document_workflow_source() -> SimpleNamespace:
    """Minimal workflow source for ``build_workflow_edit_document``."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        title="Edit document workflow",
        description="",
        status="offline",
        alias=None,
        error_handler=None,
        entrypoint=None,
        expects=None,
        expects_order=None,
        config=None,
        returns=None,
        trigger_position_x=None,
        trigger_position_y=None,
        viewport_x=None,
        viewport_y=None,
        viewport_zoom=None,
        actions=[],
        schedules=[],
        case_trigger=None,
    )


@pytest.mark.anyio
async def test_persist_edit_document_wraps_case_trigger_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An online case trigger on an unpublished workflow becomes WorkflowEditError.

    ``CaseTriggersService`` raises ``TracecatValidationError``
    for correctable authoring mistakes (e.g. enabling a case trigger before the
    workflow is published). ``persist_workflow_edit_document`` must convert that
    into a transport-neutral ``WorkflowEditError`` so the internal edit route
    (which only catches ``WorkflowEditError``/``ToolError``) returns a 400 the
    caller can fix instead of letting it escape as a 500.
    """
    from tracecat.cases.enums import CaseEventType
    from tracecat.exceptions import TracecatValidationError
    from tracecat.workflow.case_triggers.schemas import CaseTriggerConfig
    from tracecat.workflow.management import draft as draft_module
    from tracecat.workflow.management.draft import persist_workflow_edit_document

    role = _role()
    source = _edit_document_workflow_source()
    original_document = build_workflow_edit_document(cast(Any, source))
    updated_document = original_document.model_copy(
        update={
            "case_trigger": CaseTriggerConfig(
                status="online",
                event_types=[CaseEventType.CASE_CREATED],
                tag_filters=[],
            )
        }
    )

    class FailingCaseTriggersService:
        def __init__(self, session: Any, role: Role) -> None:
            self.session = session
            self.role = role

        async def upsert_case_trigger(
            self,
            workflow_id: uuid.UUID,
            params: Any,
            *,
            create_missing_tags: bool = False,
            commit: bool = True,
        ) -> None:
            raise TracecatValidationError(
                "Publish the workflow before enabling case triggers"
            )

    monkeypatch.setattr(draft_module, "CaseTriggersService", FailingCaseTriggersService)
    session = SimpleNamespace(
        add=MagicMock(), flush=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock()
    )
    service = WorkflowsManagementService(cast(Any, session), role=role)

    with pytest.raises(WorkflowEditError) as exc:
        await persist_workflow_edit_document(
            role=role,
            service=service,
            workflow=cast(Any, source),
            original_document=original_document,
            updated_document=updated_document,
        )
    assert not isinstance(exc.value, TracecatValidationError)
    assert "case trigger" in str(exc.value).lower()
    session.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("args", "action", "mapping"),
    [
        pytest.param(
            {
                "user_prompt": "hi",
                "model": {
                    "model_name": "claude-opus-4-8",
                    "model_provider": "anthropic",
                    "catalog_id": str(uuid.uuid4()),
                },
            },
            "ai.agent",
            {},
            id="keeps_id_on_no_match",
        ),
        pytest.param(
            {"value": "ok"},
            "core.transform.reshape",
            {("anthropic", "claude-opus-4-8"): uuid.uuid4()},
            id="ignores_non_agent_actions",
        ),
        pytest.param(
            {
                "user_prompt": "hi",
                "model": {
                    "model_name": "claude-opus-4-8",
                    "model_provider": "anthropic",
                },
            },
            "ai.agent",
            {("anthropic", "claude-opus-4-8"): uuid.uuid4()},
            id="skips_when_no_catalog_id",
        ),
    ],
)
async def test_correlate_agent_catalog_ids_leaves_dsl_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    action: str,
    mapping: dict[tuple[str, str], uuid.UUID],
) -> None:
    monkeypatch.setattr(
        management,
        "AgentCatalogService",
        lambda session: _FakeCatalogService(session=session, mapping=mapping),
    )
    dsl = _agent_dsl(args, action=action)

    out = await _service(_role()).correlate_agent_catalog_ids(dsl)

    assert out is dsl
    assert out.actions[0].args == args


@pytest.mark.anyio
async def test_correlate_agent_catalog_ids_caches_duplicate_tuples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated (provider, name) across actions resolves with a single query."""
    local_id = uuid.uuid4()
    fake = _FakeCatalogService(mapping={("anthropic", "claude-opus-4-8"): local_id})
    monkeypatch.setattr(management, "AgentCatalogService", lambda session: fake)

    def _agent(ref: str, foreign: str) -> dict[str, Any]:
        return {
            "ref": ref,
            "action": "ai.agent",
            "args": {
                "user_prompt": "hi",
                "model": {
                    "model_name": "claude-opus-4-8",
                    "model_provider": "anthropic",
                    "catalog_id": foreign,
                },
            },
        }

    dsl = DSLInput(
        **{
            "title": "multi agent wf",
            "description": "",
            "entrypoint": {"ref": "a1", "expects": {}},
            "actions": [
                _agent("a1", str(uuid.uuid4())),
                _agent("a2", str(uuid.uuid4())),
                _agent("a3", str(uuid.uuid4())),
            ],
        }
    )

    out = await _service(_role()).correlate_agent_catalog_ids(dsl)

    # Three agent actions, same model -> resolver queried exactly once.
    assert fake.calls == [("anthropic", "claude-opus-4-8")]
    for action in out.actions:
        assert action.args["model"]["catalog_id"] == str(local_id)


@pytest.mark.anyio
async def test_correlate_agent_catalog_ids_mixed_nested_and_flat_catalog_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested provider/name + a top-level catalog_id: the flat id is remapped.

    AgentActionArgs merges nested over flat per-key, so a missing nested
    catalog_id leaves the top-level one in force. The correlation must read and
    rewrite it instead of skipping.
    """
    old_id = uuid.uuid4()
    local_id = uuid.uuid4()
    mapping = {("anthropic", "claude-opus-4-8"): local_id}
    monkeypatch.setattr(
        management,
        "AgentCatalogService",
        lambda session: _FakeCatalogService(session=session, mapping=mapping),
    )
    dsl = _agent_dsl(
        {
            "user_prompt": "hi",
            "model": {
                "model_name": "claude-opus-4-8",
                "model_provider": "anthropic",
            },
            "catalog_id": str(old_id),
        }
    )

    out = await _service(_role()).correlate_agent_catalog_ids(dsl)

    # The effective (top-level) catalog_id is remapped.
    assert out.actions[0].args["catalog_id"] == str(local_id)
    # Nested block had no catalog_id; it is left without one.
    assert "catalog_id" not in out.actions[0].args["model"]


@pytest.mark.anyio
async def test_correlate_agent_catalog_ids_preserves_already_local_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incoming catalog_id already enabled here is kept, not re-resolved.

    A same-environment pull must not rewrite the user's selected row to another
    enabled duplicate that merely wins the (provider, name) tuple resolver.
    """
    selected_id = uuid.uuid4()
    other_enabled_id = uuid.uuid4()
    # Tuple resolver would prefer a *different* enabled row.
    mapping = {("anthropic", "claude-opus-4-8"): other_enabled_id}
    fake = _FakeCatalogService(mapping=mapping, enabled_ids={selected_id})
    monkeypatch.setattr(management, "AgentCatalogService", lambda session: fake)
    dsl = _agent_dsl(
        {
            "user_prompt": "hi",
            "model": {
                "model_name": "claude-opus-4-8",
                "model_provider": "anthropic",
                "catalog_id": str(selected_id),
            },
        }
    )

    out = await _service(_role()).correlate_agent_catalog_ids(dsl)

    # The selected id is preserved and the tuple resolver was never queried.
    assert out.actions[0].args["model"]["catalog_id"] == str(selected_id)
    assert fake.enabled_calls == [selected_id]
    assert fake.calls == []


@pytest.mark.anyio
async def test_validate_edit_document_runs_case_trigger_check_on_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate_only must run the case-trigger online-readiness check.

    Regression: previously the dry-run path returned ``valid: true`` without
    running ``CaseTriggersService`` validation, so enabling a case trigger on an
    unpublished workflow passed validation but failed on a real apply. The check
    now runs inside ``validate_workflow_edit_document`` (no commit), so a dry run
    reports the same WorkflowEditError a real apply would.
    """
    from tracecat.cases.enums import CaseEventType
    from tracecat.exceptions import TracecatValidationError
    from tracecat.workflow.case_triggers.schemas import CaseTriggerConfig
    from tracecat.workflow.management import draft as draft_module
    from tracecat.workflow.management.draft import (
        workflow_edit_document_changed_sections,
    )

    role = _role()
    source = _edit_document_workflow_source()
    original_document = build_workflow_edit_document(cast(Any, source))
    updated_document = original_document.model_copy(
        update={
            "case_trigger": CaseTriggerConfig(
                status="online",
                event_types=[CaseEventType.CASE_CREATED],
                tag_filters=[],
            )
        }
    )
    changed = workflow_edit_document_changed_sections(
        original_document, updated_document
    )
    assert "case_trigger" in changed

    class RejectingCaseTriggersService:
        def __init__(self, session: Any, role: Role) -> None:
            self.session = session
            self.role = role

        async def validate_case_trigger_config(
            self, workflow_id: Any, config: Any
        ) -> None:
            raise TracecatValidationError(
                "Publish the workflow before enabling case triggers"
            )

    monkeypatch.setattr(
        draft_module, "CaseTriggersService", RejectingCaseTriggersService
    )

    with pytest.raises(WorkflowEditError) as exc:
        await validate_workflow_edit_document(
            updated_document,
            workflow_id=WorkflowUUID.new(source.id),
            changed_sections=changed,
            session=cast(Any, SimpleNamespace()),
            role=role,
        )
    assert "case trigger" in str(exc.value).lower()


@pytest.mark.anyio
@pytest.mark.parametrize("alias_taken", [True, False], ids=["taken", "free"])
async def test_validate_edit_document_alias_uniqueness(alias_taken: bool) -> None:
    """Changing alias to one another workflow owns is a recoverable conflict.

    Regression: the edit path assigned the alias and committed with no
    IntegrityError handling, so a normal alias conflict surfaced as a 500 and a
    dry run could report it valid. ``validate_workflow_edit_document`` now
    pre-checks uniqueness and raises WorkflowEditError (-> 400/409). A free
    alias passes validation.
    """
    from tracecat.workflow.management.draft import (
        workflow_edit_document_changed_sections,
    )

    role = _role()
    source = _edit_document_workflow_source()
    original_document = build_workflow_edit_document(cast(Any, source))
    updated_document = original_document.model_copy(
        update={
            "metadata": original_document.metadata.model_copy(
                update={"alias": "taken-alias" if alias_taken else "free-alias"}
            )
        }
    )
    changed = workflow_edit_document_changed_sections(
        original_document, updated_document
    )
    assert "metadata" in changed

    # scalar() returns the owning workflow's id when the alias is taken.
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=uuid.uuid4() if alias_taken else None)
    )

    async def validate() -> None:
        await validate_workflow_edit_document(
            updated_document,
            workflow_id=WorkflowUUID.new(source.id),
            changed_sections=changed,
            session=cast(Any, session),
            role=role,
        )

    if alias_taken:
        with pytest.raises(WorkflowEditError) as exc:
            await validate()
        assert "alias" in str(exc.value).lower()
    else:
        await validate()
    session.scalar.assert_awaited_once()


@pytest.mark.anyio
async def test_validate_edit_document_rejects_reserved_alias_with_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value="customer-workflow"))

    with pytest.raises(WorkflowEditError) as exc_info:
        await _raise_if_alias_taken(
            session=cast(Any, session),
            workspace_id=uuid.uuid4(),
            workflow_id=WorkflowUUID.new(uuid.uuid4()),
            alias="tc_reserved_workflow",
        )

    assert exc_info.value.code == "validation_error"
    assert exc_info.value.details is not None
    assert exc_info.value.details["code"] == "reserved_builtin_prefix"
    assert exc_info.value.details["prefix"] == "tc_"
    session.scalar.assert_awaited_once()


@pytest.mark.anyio
async def test_persist_edit_document_maps_alias_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent alias claim at commit becomes a recoverable WorkflowEditError.

    Pre-validation catches conflicts under normal conditions, but a concurrent
    edit can claim the alias between the check and the commit. The commit's
    IntegrityError -> WorkflowEditError mapping keeps that race recoverable
    instead of letting the unique violation escape as a 500.
    """

    from tests._db_error_utils import unique_violation
    from tracecat.db.common import DBConstraints
    from tracecat.workflow.management.draft import persist_workflow_edit_document

    role = _role()
    source = _edit_document_workflow_source()
    original_document = build_workflow_edit_document(cast(Any, source))
    updated_document = original_document.model_copy(
        update={
            "metadata": original_document.metadata.model_copy(
                update={"alias": "raced-alias"}
            )
        }
    )

    integrity_error = unique_violation(DBConstraints.WORKFLOW_ALIAS_UNIQUE_IN_WORKSPACE)

    commit_mock = AsyncMock(side_effect=integrity_error)
    session = SimpleNamespace(
        add=MagicMock(),
        flush=AsyncMock(),
        commit=commit_mock,
        rollback=AsyncMock(),
        refresh=AsyncMock(),
    )
    service = WorkflowsManagementService(cast(Any, session), role=role)

    with pytest.raises(WorkflowEditError) as exc:
        await persist_workflow_edit_document(
            role=role,
            service=service,
            workflow=cast(Any, source),
            original_document=original_document,
            updated_document=updated_document,
        )
    assert "alias" in str(exc.value).lower()
    session.rollback.assert_awaited_once()


@pytest.mark.anyio
async def test_publish_workflow_invalid_draft_returns_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid/empty draft yields a WorkflowPublishResult with errors, not a raise.

    publish_workflow returns structured errors so the MCP tool, commit route, and
    internal route can each render them; only the internal route turns them into a
    400. version is None and the result is not ``ok``.
    """
    from tracecat.exceptions import TracecatValidationError
    from tracecat.identifiers.workflow import WorkflowUUID
    from tracecat.workflow.management.management import WorkflowPublishResult

    role = _role()
    session = SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())
    service = WorkflowsManagementService(cast(Any, session), role=role)
    service.get_workflow = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(id=uuid.uuid4(), version=1)
    )

    async def fail_build(_workflow: Any) -> Any:
        raise TracecatValidationError("Workflow has no actions.")

    monkeypatch.setattr(service, "build_dsl_from_workflow", fail_build)

    result = await service.publish_workflow(WorkflowUUID.new(uuid.uuid4()))

    assert isinstance(result, WorkflowPublishResult)
    assert result.version is None
    assert not result.ok
    assert len(result.errors) == 1
    session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_publish_workflow_dsl_error_keeps_action_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DSL error naming an action is returned with its ref for the canvas."""
    from tracecat.exceptions import TracecatDSLError
    from tracecat.identifiers.workflow import WorkflowUUID

    role = _role()
    session = SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())
    service = WorkflowsManagementService(cast(Any, session), role=role)
    service.get_workflow = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(id=uuid.uuid4(), version=1)
    )

    async def fail_build(_workflow: Any) -> Any:
        raise TracecatDSLError("Invalid expression", ref="build_payload")

    monkeypatch.setattr(service, "build_dsl_from_workflow", fail_build)

    result = await service.publish_workflow(WorkflowUUID.new(uuid.uuid4()))

    assert [error.root.ref for error in result.errors] == ["build_payload"]
    assert result.errors[0].root.msg == "Invalid expression"
    session.commit.assert_not_awaited()


def test_normalize_persisted_revision_adds_missing_layout_entries() -> None:
    """A definition action without a layout entry must not desync dry-run revision.

    Regression: ``normalize_workflow_edit_document_for_persisted_revision`` only
    stripped orphan layout entries; it did not add entries for definition actions
    missing from the layout. The real persist path recreates the action and
    ``build_workflow_edit_document`` emits a layout entry at (0.0, 0.0) for it, so
    a ``validate_only`` patch that adds an action without a ``/layout/actions``
    entry produced a draft_revision that could not match the post-apply revision,
    causing the next edit to 409. The normalizer now adds the default entry so the
    dry-run and post-persist revisions agree.
    """
    from tracecat.workflow.management.draft import (
        compute_workflow_edit_revision,
        normalize_workflow_edit_document_for_persisted_revision,
    )

    skeleton = build_workflow_edit_document(
        cast(Any, _edit_document_workflow_source())
    ).model_dump(mode="json")

    # Post-persist shape: action present in the definition AND the layout (the
    # default (0.0, 0.0) entry build_workflow_edit_document emits for it).
    persisted = json.loads(json.dumps(skeleton))
    persisted["definition"]["actions"] = [
        {
            "ref": "notify",
            "action": "core.transform.reshape",
            "args": {},
            "depends_on": [],
        }
    ]
    persisted["definition"]["entrypoint"] = {"ref": "notify", "expects": {}}
    persisted["layout"]["actions"] = [{"ref": "notify", "x": 0.0, "y": 0.0}]
    persisted_revision = compute_workflow_edit_revision(
        WorkflowEditDocument.model_validate(persisted)
    )

    # Dry-run shape: same definition, but the patch omitted the layout entry.
    dry = json.loads(json.dumps(persisted))
    dry["layout"]["actions"] = []
    dry_doc = WorkflowEditDocument.model_validate(dry)

    # Without normalization the revisions diverge (the bug)...
    assert compute_workflow_edit_revision(dry_doc) != persisted_revision
    # ...with normalization they agree (the fix).
    normalized = normalize_workflow_edit_document_for_persisted_revision(dry_doc)
    assert compute_workflow_edit_revision(normalized) == persisted_revision


def test_normalize_persisted_revision_drops_orphan_layout_entries() -> None:
    """Layout entries for refs no longer in the definition are still dropped."""
    from tracecat.workflow.management.draft import (
        normalize_workflow_edit_document_for_persisted_revision,
    )

    skeleton = build_workflow_edit_document(
        cast(Any, _edit_document_workflow_source())
    ).model_dump(mode="json")
    payload = json.loads(json.dumps(skeleton))
    # Layout references an action that does not exist in the definition.
    payload["layout"]["actions"] = [{"ref": "ghost", "x": 1.0, "y": 2.0}]
    document = WorkflowEditDocument.model_validate(payload)

    normalized = normalize_workflow_edit_document_for_persisted_revision(document)

    assert [a.ref for a in normalized.layout.actions] == []


# ---------------------------------------------------------------------------
# run_workflow
# ---------------------------------------------------------------------------


def _run_dsl(**stmt: Any) -> DSLInput:
    """Minimal valid DSL with optional action overrides."""
    return DSLInput(
        **{
            "title": "run workflow test",
            "description": "",
            "entrypoint": {"ref": "start", "expects": {}},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                    **stmt,
                }
            ],
        }
    )


class _FakeExecService:
    """Records which dispatch method was called and with what kwargs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def create_draft_workflow_execution_wait_for_start(self, **kwargs: Any):
        self.calls.append(("draft", kwargs))
        return {
            "message": "Draft workflow execution started",
            "wf_id": kwargs["wf_id"],
            "wf_exec_id": "wf-exec-draft",
        }

    async def create_workflow_execution_wait_for_start(self, **kwargs: Any):
        self.calls.append(("published", kwargs))
        return {
            "message": "Workflow execution started",
            "wf_id": kwargs["wf_id"],
            "wf_exec_id": "wf-exec-published",
        }


def _patch_exec_service(monkeypatch: pytest.MonkeyPatch) -> _FakeExecService:
    """Patch the locally-imported WorkflowExecutionsService.connect."""
    from tracecat.workflow.executions import service as exec_service_module

    fake = _FakeExecService()

    async def _connect(role: Any = None, *, session: Any = None) -> _FakeExecService:
        return fake

    monkeypatch.setattr(
        exec_service_module.WorkflowExecutionsService, "connect", _connect
    )
    return fake


def _locked_session(actions: list[Any]) -> Any:
    result = MagicMock()
    result.scalars.return_value.all.return_value = actions
    return SimpleNamespace(execute=AsyncMock(return_value=result))


@pytest.mark.anyio
async def test_locked_action_results_without_locks_skips_exec_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(_role())
    service.session = _locked_session([])
    fake_exec = _patch_exec_service(monkeypatch)

    assert (
        await service.locked_action_results(WorkflowUUID.new_uuid4(), _run_dsl()) == {}
    )
    assert fake_exec.calls == []


@pytest.mark.anyio
async def test_locked_action_results_skips_unusable_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf_id = WorkflowUUID.new_uuid4()
    other_wf = WorkflowUUID.new_uuid4()
    good = f"{wf_id.short()}/exec_good"
    gone = f"{wf_id.short()}/exec_gone"
    foreign = f"{other_wf.short()}/exec_other"
    service = _service(_role())
    service.session = _locked_session(
        [
            SimpleNamespace(ref="a", locked_execution_id=good),
            SimpleNamespace(ref="b", locked_execution_id=gone),
            SimpleNamespace(ref="c", locked_execution_id=foreign),
        ]
    )
    fake_exec = _patch_exec_service(monkeypatch)
    sources: dict[str, Any] = {good: object()}

    async def _get_rerun_source(exec_id: str) -> Any:
        if exec_id not in sources:
            raise TracecatNotFoundError("gone")
        return sources[exec_id]

    fake_exec.get_rerun_source = _get_rerun_source  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    fixed = object()
    match = MagicMock(return_value=SimpleNamespace(fixed={"a": fixed}))
    monkeypatch.setattr(management, "match_rerun_actions", match)

    dsl = _run_dsl()
    results = await service.locked_action_results(wf_id, dsl)

    assert results == {"a": fixed}
    match.assert_called_once_with(sources[good], dsl, fixed_action_refs=["a"])


@pytest.mark.anyio
async def test_locked_action_results_scopes_actions_to_workspace() -> None:
    role = _role()
    service = _service(role)
    service.session = _locked_session([])

    await service.locked_action_results(WorkflowUUID.new_uuid4(), _run_dsl())

    stmt = service.session.execute.await_args.args[0]
    assert "action.workspace_id = :workspace_id_1" in str(stmt)
    assert stmt.compile().params["workspace_id_1"] == role.workspace_id


@pytest.mark.anyio
async def test_list_lock_statuses_flags_only_missing_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.workflow.actions.service import WorkflowActionService

    wf_id = WorkflowUUID.new_uuid4()
    ok = f"{wf_id.short()}/exec_ok"
    gone = f"{wf_id.short()}/exec_gone"
    flaky = f"{wf_id.short()}/exec_flaky"
    service = WorkflowActionService(cast(Any, object()), role=_role())
    service.session = _locked_session(
        [
            SimpleNamespace(ref="a", locked_execution_id=ok),
            SimpleNamespace(ref="b", locked_execution_id=gone),
            SimpleNamespace(ref="c", locked_execution_id=flaky),
            SimpleNamespace(ref="d", locked_execution_id=ok),
        ]
    )
    fake_exec = _patch_exec_service(monkeypatch)
    checked: list[str] = []

    async def _get_execution(exec_id: str) -> Any:
        checked.append(exec_id)
        if exec_id == flaky:
            raise RuntimeError("temporal unavailable")
        return None if exec_id == gone else object()

    fake_exec.get_execution = _get_execution  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    statuses = await service.list_lock_statuses(wf_id)

    assert {s.ref: s.available for s in statuses} == {
        "a": True,
        "b": False,
        "c": True,
        "d": True,
    }
    assert sorted(checked) == sorted({ok, gone, flaky})


@pytest.mark.anyio
async def test_list_lock_statuses_without_locks_skips_exec_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.workflow.actions.service import WorkflowActionService

    service = WorkflowActionService(cast(Any, object()), role=_role())
    service.session = _locked_session([])
    fake_exec = _patch_exec_service(monkeypatch)

    assert await service.list_lock_statuses(WorkflowUUID.new_uuid4()) == []
    assert fake_exec.calls == []


@pytest.mark.anyio
async def test_run_workflow_draft_validation_error_does_not_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(_role())
    dsl = _run_dsl()
    monkeypatch.setattr(service, "get_workflow", AsyncMock(return_value=object()))
    monkeypatch.setattr(service, "build_dsl_from_workflow", AsyncMock(return_value=dsl))

    # One validation error from the tiered validator.
    fake_error = SimpleNamespace(
        root=SimpleNamespace(model_dump=lambda mode="json": {"msg": "boom"})
    )
    monkeypatch.setattr(
        management, "validate_dsl", AsyncMock(return_value=[fake_error])
    )
    fake_exec = _patch_exec_service(monkeypatch)

    with pytest.raises(TracecatValidationError):
        await service.run_workflow(WorkflowUUID.new_uuid4(), use_draft=True)
    assert fake_exec.calls == []


@pytest.mark.anyio
async def test_run_workflow_published_latest_uses_definition_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf_id = WorkflowUUID.new_uuid4()
    dsl = _run_dsl()
    lock = {
        "origins": {"tracecat_registry": "test-version"},
        "actions": {"core.transform.reshape": "tracecat_registry"},
        "origin_fingerprints": {},
    }
    defn = SimpleNamespace(content=dsl.model_dump(), registry_lock=lock, version=1)

    captured: dict[str, Any] = {}

    class _FakeDefnService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def get_definition_by_workflow_id(
            self, workflow_id: Any, *, version: int | None = None
        ):
            captured["version"] = version
            return defn

    monkeypatch.setattr(management, "WorkflowDefinitionsService", _FakeDefnService)
    fake_exec = _patch_exec_service(monkeypatch)

    resp = await _service(_role()).run_workflow(wf_id, use_draft=False)

    assert resp["wf_exec_id"] == "wf-exec-published"
    assert captured["version"] is None
    assert [name for name, _ in fake_exec.calls] == ["published"]
    _, kwargs = fake_exec.calls[0]
    assert isinstance(kwargs["registry_lock"], RegistryLock)


@pytest.mark.anyio
async def test_create_actions_from_dsl_persists_action_environment() -> None:
    """Action-level ``environment`` must survive DSL -> Action control_flow."""
    role = _role()
    session = SimpleNamespace(add=MagicMock(), flush=AsyncMock())
    service = WorkflowsManagementService(cast(Any, session), role=role)
    dsl = DSLInput.model_validate(
        {
            "title": "env",
            "description": "",
            "entrypoint": {"ref": "a", "expects": {}},
            "actions": [
                {
                    "ref": "a",
                    "action": "core.transform.reshape",
                    "args": {"value": 1},
                    "environment": "prod",
                },
                {
                    "ref": "b",
                    "action": "core.transform.reshape",
                    "args": {"value": 2},
                    "depends_on": ["a"],
                },
            ],
        }
    )

    actions = await service.create_actions_from_dsl(dsl, workflow_id=uuid.uuid4())

    by_ref = {a.ref: a for a in actions}
    assert by_ref["a"].control_flow["environment"] == "prod"
    assert by_ref["b"].control_flow["environment"] is None


_OVERLONG_EXPRESSION = "${{ " + " && ".join(["True"] * 250) + " }}"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("run_if", _OVERLONG_EXPRESSION, id="run_if"),
        pytest.param("for_each", _OVERLONG_EXPRESSION, id="for_each"),
        pytest.param("wait_until", "not a date", id="wait_until"),
    ],
)
def test_control_flow_from_statement_raises_user_facing_error(
    field: str, value: str
) -> None:
    stmt = _run_dsl(**{field: value}).actions[0]

    with pytest.raises(TracecatValidationError) as exc:
        ActionControlFlow.from_statement(stmt)

    message = str(exc.value)
    assert "'start'" in message
    assert value not in message
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert [detail.loc for detail in exc.value.detail or []] == [(field,)]


def test_control_flow_from_statement_copies_every_field() -> None:
    stmt = ActionStatement(
        ref="notify",
        action="core.transform.reshape",
        run_if="${{ True }}",
        for_each="${{ for var.x in [1] }}",
        retry_policy=ActionRetryPolicy(max_attempts=3),
        start_delay=5.0,
        wait_until="tomorrow",
        join_strategy=JoinStrategy.ANY,
        environment="prod",
        tunnel="edge",
        mask_output=True,
        unsafe_disable_secret_error_withholding=True,
    )

    control_flow = ActionControlFlow.from_statement(stmt)

    for name in ActionControlFlow.model_fields:
        assert getattr(control_flow, name) == getattr(stmt, name), name


@pytest.mark.anyio
async def test_create_workflow_from_dsl_returns_control_flow_errors() -> None:
    dsl = _run_dsl(run_if=_OVERLONG_EXPRESSION)

    response = await _service(_role()).create_workflow_from_dsl(
        dsl.model_dump(mode="json")
    )

    assert response.workflow is None
    assert response.errors is not None
    [error] = response.errors
    assert error.root.model_dump(mode="json")["detail"][0]["loc"] == ["run_if"]


@pytest.mark.anyio
async def test_validate_edit_document_rejects_overlong_run_if() -> None:
    """An overlong ``run_if`` fails validation instead of erroring during persist."""
    source = _edit_document_workflow_source()
    data = build_workflow_edit_document(cast(Any, source)).model_dump(mode="json")
    data["definition"]["actions"] = [
        {
            "ref": "notify",
            "action": "core.transform.reshape",
            "args": {},
            "run_if": _OVERLONG_EXPRESSION,
        }
    ]
    data["definition"]["entrypoint"] = {"ref": "notify", "expects": {}}
    document = WorkflowEditDocument.model_validate(data)

    with pytest.raises(WorkflowEditError) as exc:
        await validate_workflow_edit_document(
            document, workflow_id=WorkflowUUID.new(source.id)
        )

    assert exc.value.code == "validation_error"
    details = json.dumps(exc.value.details)
    assert "run_if" in details
    assert "1000 characters" in details
    assert _OVERLONG_EXPRESSION not in details
