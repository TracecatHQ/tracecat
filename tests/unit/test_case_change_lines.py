"""End to end: every case change writes old and new values a case can be rebuilt from.

Drives the real cases, comments, tags, dropdowns and fields services against
Postgres, then reads ``case_event_change`` back: one line per changed field,
in the event's change set, holding both values. Deleting definitions and
cases keeps the history, and an agent's reply to a mention is credited to the
agent.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.agent_invocations.completion import (
    CaseCommentAgentInvocationCompletionService,
)
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownDefinitionCreate,
    CaseDropdownDefinitionUpdate,
    CaseDropdownOptionCreate,
    CaseDropdownValueInput,
)
from tracecat.cases.dropdowns.service import (
    CaseDropdownDefinitionsService,
    CaseDropdownValuesService,
)
from tracecat.cases.enums import (
    CaseCommentAgentInvocationStatus,
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
)
from tracecat.cases.event_schemas import CaseViewedEvent, FieldDiff, TaskUpdatedEvent
from tracecat.cases.events import CaseEventsService
from tracecat.cases.rows.schemas import CaseTableRowLinkCreate
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.schemas import (
    CaseCommentCreate,
    CaseCommentUpdate,
    CaseCreate,
    CaseFieldCreate,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.service import (
    CaseCommentsService,
    CaseFieldsService,
    CasesService,
    CaseTasksService,
)
from tracecat.cases.tags.service import CaseTagsService
from tracecat.cases.user_removal import record_user_unassigned
from tracecat.cases.versions.service import CaseVersionsService
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.service import ChangeSetService
from tracecat.change_sets.types import AgentActor
from tracecat.change_sets.values import json_equal
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    Case,
    CaseComment,
    CaseCommentAgentInvocation,
    CaseCommentMention,
    CaseDurationDefinition,
    CaseEvent,
    CaseEventChange,
    CaseTask,
    ChangeSet,
    ResponseAction,
    Table,
    User,
    Workflow,
    Workspace,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableRowInsert
from tracecat.tables.service import TablesService
from tracecat.tags.schemas import TagCreate, TagUpdate
from tracecat.workflow.management.management import WorkflowsManagementService

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture(autouse=True)
def no_after_commit_work() -> Iterator[None]:
    """Skip duration syncs and agent turns: they run in their own sessions."""
    with (
        patch(
            "tracecat.cases.events.sync_case_duration",
            new=AsyncMock(return_value=True),
        ),
        patch("tracecat.cases.service.invoke_comment_agent_turns_after_commit"),
    ):
        yield


async def _lines(
    session: AsyncSession, case_id: uuid.UUID
) -> list[tuple[str, str, Any, Any]]:
    """Each line of a case as (event type, field key, old, new), oldest first."""
    rows = await session.execute(
        sa.select(
            CaseEvent.type,
            CaseEventChange.field_key,
            CaseEventChange.old_value,
            CaseEventChange.new_value,
        )
        .join(CaseEvent, CaseEvent.id == CaseEventChange.event_id)
        .where(CaseEventChange.case_id == case_id)
        .order_by(CaseEvent.surrogate_id, CaseEventChange.field_key)
    )
    return [(t.value, key, old, new) for t, key, old, new in rows.tuples()]


def _case_create() -> CaseCreate:
    return CaseCreate(
        summary="Case",
        description="",
        status=CaseStatus.NEW,
        priority=CasePriority.LOW,
        severity=CaseSeverity.LOW,
    )


async def _events(session: AsyncSession, case_id: uuid.UUID) -> list[CaseEvent]:
    return list(
        await session.scalars(
            sa.select(CaseEvent)
            .where(CaseEvent.case_id == case_id)
            .order_by(CaseEvent.surrogate_id)
        )
    )


async def test_case_changes_write_old_and_new_values(
    session: AsyncSession, svc_role: Role
) -> None:
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(CaseFieldCreate(name="hostname", type=SqlType.TEXT))
    dropdowns = CaseDropdownDefinitionsService(session=session, role=svc_role)
    definition = await dropdowns.create_definition(
        CaseDropdownDefinitionCreate(
            name="Source", ref="source", is_ordered=False, options=[]
        )
    )
    email = await dropdowns.add_option(
        definition.id, CaseDropdownOptionCreate(label="Email", ref="email")
    )

    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        CaseCreate(
            summary="Phishing",
            description="First draft",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
            payload={"ips": ["10.0.0.1"], "user": "alice"},
            fields={"hostname": "web-1"},
            dropdown_values=[
                CaseDropdownValueInput(definition_ref="source", option_ref="email")
            ],
        ),
        tags=["triage"],
        create_missing_tags=True,
    )
    case_id = case.id

    await cases.update_case(
        case,
        CaseUpdate(
            status=CaseStatus.IN_PROGRESS,
            description="Second draft",
            payload={"ips": ["10.0.0.1", "10.0.0.2"], "user": "bob"},
        ),
    )
    versions = await CaseVersionsService(session=session, role=svc_role).list_versions(
        case_id=case_id, page=PageParams(limit=10)
    )
    first_draft = next(v for v in versions.items if v.version == 1)
    await cases.restore_version(case_id=case_id, version_id=first_draft.id)

    comments = CaseCommentsService(session=session, role=svc_role)
    comment = await comments.create_comment(
        case, CaseCommentCreate(content="Looks bad")
    )
    await comments.update_comment(comment, CaseCommentUpdate(content="Looks fine"))

    # Setting a dropdown to the option it already has records nothing.
    await CaseDropdownValuesService(
        session=session, role=svc_role
    ).set_value_from_input(
        case_id, CaseDropdownValueInput(definition_ref="source", option_ref="email")
    )

    lines = await _lines(session, case_id)
    created = [line for line in lines if line[0] == "case_created"]
    [snapshot] = [new for _, key, old, new in created if key == "case" and old is None]
    # Besides the snapshot, a line per value the creator set: not the
    # payload or status, and not the verdict or assignee it left empty.
    assert [line[1:] for line in created if line[1] != "case"] == [
        ("description", None, "First draft"),
        ("field:hostname", None, "web-1"),
        ("priority", None, "low"),
        ("severity", None, "low"),
        ("summary", None, "Phishing"),
    ]
    assert snapshot["summary"] == "Phishing"
    assert snapshot["payload"] == {"ips": ["10.0.0.1"], "user": "alice"}
    assert snapshot["fields"] == {"hostname": "web-1"}
    # The tag and dropdown follow as their own lines in the same change,
    # keyed by ID.
    triage = await CaseTagsService(session=session, role=svc_role).get_tag_by_ref(
        "triage"
    )
    assert ("tag_added", f"tag:{triage.id}", False, True) in lines
    assert (
        "dropdown_value_changed",
        f"dropdown:{definition.id}",
        None,
        str(email.id),
    ) in lines
    assert ("status_changed", "status", "new", "in_progress") in lines
    assert (
        "payload_changed",
        "payload",
        {"ips": ["10.0.0.1"], "user": "alice"},
        {"ips": ["10.0.0.1", "10.0.0.2"], "user": "bob"},
    ) in lines
    assert [line for line in lines if line[1] == "description"] == [
        ("case_created", "description", None, "First draft"),
        ("description_changed", "description", "First draft", "Second draft"),
        ("description_changed", "description", "Second draft", "First draft"),
    ]
    assert [line[2:] for line in lines if line[1] == f"comment:{comment.id}"] == [
        (None, "Looks bad"),
        ("Looks bad", "Looks fine"),
    ]
    assert sum(line[0] == "dropdown_value_changed" for line in lines) == 1

    events = await _events(session, case_id)
    by_type = {event.type: event for event in events}
    assert by_type[CaseEventType.PAYLOAD_CHANGED].data["patch"] == [
        {"op": "add", "path": "/ips/1", "value": "10.0.0.2"},
        {"op": "replace", "path": "/user", "value": "bob"},
    ]
    restored = [e for e in events if e.type == CaseEventType.DESCRIPTION_CHANGED][-1]
    assert restored.data["restored_from_version_id"] == str(first_draft.id)
    assert restored.data["version_id"] is not None
    # Comment text, before and after an edit too, and whole payloads go to
    # the lines only.
    assert "content" not in by_type[CaseEventType.COMMENT_CREATED].data
    assert "old_content" not in by_type[CaseEventType.COMMENT_UPDATED].data
    assert "new_content" not in by_type[CaseEventType.COMMENT_UPDATED].data
    assert "old" not in by_type[CaseEventType.PAYLOAD_CHANGED].data

    # Every line carries its event's change set; the update shares one.
    rows = await session.execute(
        sa.select(
            CaseEvent.type, CaseEvent.change_set_id, CaseEventChange.change_set_id
        )
        .join(CaseEvent, CaseEvent.id == CaseEventChange.event_id)
        .where(CaseEventChange.case_id == case_id)
    )
    triples = rows.tuples().all()
    assert triples
    for _, event_change_set_id, line_change_set_id in triples:
        assert event_change_set_id is not None
        assert line_change_set_id == event_change_set_id
    update_sets = {
        cs
        for t, cs, _ in triples
        if t in (CaseEventType.STATUS_CHANGED, CaseEventType.PAYLOAD_CHANGED)
    }
    assert len(update_sets) == 1

    # Viewing a case changes nothing, so it writes no lines.
    viewed = await CaseEventsService(session=session, role=svc_role).create_event(
        case, CaseViewedEvent()
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CaseEventChange)
            .where(CaseEventChange.event_id == viewed.id)
        )
        == 0
    )


async def test_tag_and_dropdown_keys_survive_renames(
    session: AsyncSession, svc_role: Role
) -> None:
    dropdowns = CaseDropdownDefinitionsService(session=session, role=svc_role)
    definition = await dropdowns.create_definition(
        CaseDropdownDefinitionCreate(
            name="Source", ref="source", is_ordered=False, options=[]
        )
    )
    email = await dropdowns.add_option(
        definition.id, CaseDropdownOptionCreate(label="Email", ref="email")
    )
    tags = CaseTagsService(session=session, role=svc_role)
    tag = await tags.create_tag(TagCreate(name="Triage"))
    tag_id = tag.id

    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        CaseCreate(
            summary="Case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
            dropdown_values=[
                CaseDropdownValueInput(definition_ref="source", option_ref="email")
            ],
        ),
        tags=[tag.ref],
    )
    case_id = case.id

    # Renaming changes the refs but not the IDs the lines are keyed by.
    tag = await tags.update_tag(tag, TagUpdate(name="Needs review"))
    renamed_ref = tag.ref
    assert renamed_ref != "triage"
    await dropdowns.update_definition(
        definition, CaseDropdownDefinitionUpdate(ref="origin")
    )
    await tags.remove_case_tag(case_id, str(tag_id))
    await tags.add_case_tag(case_id, str(tag_id))
    await cases.delete_case(case)

    lines = await _lines(session, case_id)
    assert [line[2:] for line in lines if line[1] == f"tag:{tag_id}"] == [
        (False, True),
        (True, False),
        (False, True),
    ]
    [deleted] = [line for line in lines if line[0] == "case_deleted"]
    snapshot = deleted[2]
    # The snapshot names tags and dropdowns by the same IDs, with the refs
    # they had at the time.
    assert snapshot["tags"] == [{"id": str(tag_id), "ref": renamed_ref}]
    assert snapshot["dropdowns"] == {
        str(definition.id): {"ref": "origin", "option_id": str(email.id)}
    }


async def test_deletes_keep_history(session: AsyncSession, svc_role: Role) -> None:
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(CaseFieldCreate(name="host", type=SqlType.TEXT))
    tags = CaseTagsService(session=session, role=svc_role)
    tag = await tags.create_tag(TagCreate(name="Noisy"))
    tag_id = tag.id

    cases = CasesService(session=session, role=svc_role)
    created: list[Case] = []
    for summary in ("One", "Two", "Three"):
        created.append(
            await cases.create_case(
                CaseCreate(
                    summary=summary,
                    description="",
                    status=CaseStatus.NEW,
                    priority=CasePriority.LOW,
                    severity=CaseSeverity.LOW,
                    fields={"host": f"{summary.lower()}-host"},
                ),
                tags=[tag.ref],
            )
        )
    one, two, three = created
    ids = [case.id for case in created]
    child = await cases.create_case(
        _case_create().model_copy(update={"parent_id": one.id})
    )
    child_id = child.id
    batch_child = await cases.create_case(
        _case_create().model_copy(update={"parent_id": two.id})
    )
    batch_child_id = batch_child.id

    # Deleting the tag and the field removes their values from every case,
    # and records that on each case.
    await tags.delete_tag(tag)
    await fields.delete_field("host")
    for case_id, summary in zip(ids, ("one", "two", "three"), strict=True):
        lines = await _lines(session, case_id)
        assert lines[-2:] == [
            ("tag_removed", f"tag:{tag_id}", True, False),
            ("fields_changed", "field:host", f"{summary}-host", None),
        ]
    # One change set per request, shared by every case it touched.
    tag_removed_sets = set(
        await session.scalars(
            sa.select(CaseEvent.change_set_id).where(
                CaseEvent.case_id.in_(ids),
                CaseEvent.type == CaseEventType.TAG_REMOVED,
            )
        )
    )
    assert len(tag_removed_sets) == 1

    one_id = one.id
    await cases.delete_case(one)
    result = await cases.batch_delete_cases([two.id, three.id, batch_child_id])
    assert result.succeeded == 3
    # Whichever order the batch deleted them in, the sub-case's last snapshot
    # agrees with its history: no parent once it recorded losing it.
    child_lines = await _lines(session, batch_child_id)
    lost_parent = any(line[0] == "parent_changed" for line in child_lines)
    assert child_lines[-1][2]["parent_id"] == (None if lost_parent else str(two.id))

    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(Case).where(Case.id.in_(ids))
        )
        == 0
    )
    for case_id in ids:
        events = await _events(session, case_id)
        assert events[0].type == CaseEventType.CASE_CREATED
        assert events[-1].type == CaseEventType.CASE_DELETED
        lines = await _lines(session, case_id)
        event_type, field_key, deleted_snapshot, _ = lines[-1]
        assert (event_type, field_key) == ("case_deleted", "case")
        assert deleted_snapshot["id"] == str(case_id)
        assert deleted_snapshot["case_number"] is not None
        # The tag and field were gone before the case was.
        assert deleted_snapshot["tags"] == []
        assert deleted_snapshot["fields"] == {}
        assert lines[-1][3] is None

    # Deleting the parent clears the child's parent, and the child records it.
    assert (await _lines(session, child_id))[-1] == (
        "parent_changed",
        "parent",
        str(one_id),
        None,
    )
    deleted = await _events(session, one_id)
    assert deleted[-1].data["snapshot"]["summary"] == "One"
    # The deleted case's events still read through the events API, by ID.
    events = CaseEventsService(session=session, role=svc_role)
    listed = await events.list_events_with_users(one_id)
    assert listed.events[0].root.type == CaseEventType.CASE_DELETED
    # An ID that never was a case, and has no events, is not found.
    with pytest.raises(TracecatNotFoundError):
        await events.list_events_with_users(uuid.uuid4())


async def test_definition_deletes_sync_only_the_affected_cases_durations(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    tags = CaseTagsService(session=session, role=svc_role)
    cases = CasesService(session=session, role=svc_role)
    first = await tags.create_tag(TagCreate(name="First"))
    second = await tags.create_tag(TagCreate(name="Second"))
    tagged = await cases.create_case(_case_create(), tags=[first.ref, second.ref])
    await cases.create_case(_case_create())

    with patch(
        "tracecat.cases.events.enqueue_case_duration_sync_after_commit"
    ) as enqueue:
        # No duration definitions: nothing can start or end on the removal.
        await tags.delete_tag(first)
        assert enqueue.call_count == 0

        session.add(
            CaseDurationDefinition(
                workspace_id=svc_role.workspace_id,
                name="Time to triage",
                start_event_type=CaseEventType.CASE_CREATED,
                end_event_type=CaseEventType.TAG_REMOVED,
            )
        )
        await session.commit()
        await tags.delete_tag(second)

    # Only the case that had the tag, not a workspace-wide backfill.
    assert [
        (call.kwargs["case_id"], call.kwargs["event_type"])
        for call in enqueue.call_args_list
    ] == [(tagged.id, CaseEventType.TAG_REMOVED.value)]


async def test_agent_reply_is_credited_to_the_agent(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        CaseCreate(
            summary="Mention",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    preset = AgentPreset(
        workspace_id=svc_role.workspace_id,
        name="Investigator",
        slug=f"investigator-{uuid.uuid4().hex[:8]}",
        model_name="gpt-4o-mini",
        model_provider="openai",
    )
    session.add(preset)
    await session.commit()
    comments = CaseCommentsService(session=session, role=svc_role)
    source = await comments.create_comment(
        case,
        CaseCommentCreate(content=f"[@Investigator](mention://agent/{preset.id})"),
    )
    invocation = await session.scalar(
        sa.select(CaseCommentAgentInvocation)
        .join(
            CaseCommentMention,
            CaseCommentMention.id == CaseCommentAgentInvocation.mention_id,
        )
        .where(CaseCommentMention.comment_id == source.id)
    )
    assert invocation is not None
    agent_session = AgentSession(
        workspace_id=svc_role.workspace_id,
        entity_type="case",
        entity_id=case.id,
        agent_preset_id=preset.id,
    )
    session.add(agent_session)
    await session.flush()
    invocation.session_id = agent_session.id
    invocation.status = CaseCommentAgentInvocationStatus.RUNNING.value
    await session.commit()

    reply = await CaseCommentAgentInvocationCompletionService(
        session, svc_role
    ).create_reply_and_mark_succeeded(agent_session.id, "Nothing malicious")
    assert reply is not None

    row = (
        await session.execute(
            sa.select(CaseEvent, ChangeSet)
            .join(ChangeSet, ChangeSet.id == CaseEvent.change_set_id)
            .where(CaseEvent.case_id == case.id)
            .order_by(CaseEvent.surrogate_id.desc())
            .limit(1)
        )
    ).one()
    event, change_set = row.tuple()
    assert event.type == CaseEventType.COMMENT_REPLY_CREATED
    assert event.user_id is None
    assert change_set.actor_type == ChangeActorType.AGENT
    assert change_set.actor_id == agent_session.id
    assert change_set.on_behalf_of_user_id == svc_role.user_id
    assert change_set.agent_preset_id == preset.id
    lines = await _lines(session, case.id)
    assert lines[-1] == (
        "comment_reply_created",
        f"comment:{reply.id}",
        None,
        "Nothing malicious",
    )


async def test_agent_change_sets_are_kept_apart_by_whom_they_act_for(
    session: AsyncSession, svc_role: Role
) -> None:
    assert svc_role.workspace_id is not None
    agent_session = AgentSession(
        workspace_id=svc_role.workspace_id, entity_type="case", entity_id=uuid.uuid4()
    )
    session.add(agent_session)
    await session.flush()
    change_sets = ChangeSetService(session=session, role=svc_role)
    first, second = uuid.uuid4(), uuid.uuid4()

    for_first = await change_sets.current_id(
        agent=AgentActor(session_id=agent_session.id, on_behalf_of_user_id=first)
    )
    for_second = await change_sets.current_id(
        agent=AgentActor(session_id=agent_session.id, on_behalf_of_user_id=second)
    )
    # A named agent takes precedence over system, so system shares its key.
    again = await change_sets.current_id(
        system=True,
        agent=AgentActor(session_id=agent_session.id, on_behalf_of_user_id=first),
    )

    assert for_first != for_second
    assert again == for_first


async def test_deletes_elsewhere_record_what_they_clear_on_cases(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace
) -> None:
    """Deleting a table, a workflow or a user records what it took off cases.

    Each delete clears case data through a foreign key (a row link, a task's
    workflow and response action, an assignee), so it must record that on the
    case first.
    """
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    case_id = case.id

    # A table whose row is linked to the case.
    tables = TablesService(session=session, role=svc_role)
    table = await tables.create_table(
        TableCreate(
            name=f"audit_{uuid.uuid4().hex[:8]}",
            columns=[TableColumnCreate(name="value", type=SqlType.TEXT)],
        )
    )
    table_id = table.id
    row = await tables.insert_row(table, TableRowInsert(data={"value": "a"}))
    row_id = row["id"]
    rows = CaseTableRowsService(session=session, role=svc_role)
    await rows.link_row(
        case=case, params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_id)
    )
    await rows.record_table_deleted(table)
    await tables.delete_table(table)
    assert (await _lines(session, case_id))[-1] == (
        "table_row_unlinked",
        f"row:{table_id}:{row_id}",
        True,
        False,
    )

    # A task that runs a workflow through its response action.
    workflow = Workflow(
        title="audit-workflow",
        workspace_id=svc_workspace.id,
        description="",
        status="active",
    )
    session.add(workflow)
    await session.flush()
    action = ResponseAction(
        workspace_id=svc_workspace.id, kind="workflow", workflow_id=workflow.id
    )
    session.add(action)
    await session.commit()
    workflow_id = WorkflowUUID.new(workflow.id)
    action_id = action.id
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(
        case_id, CaseTaskCreate(title="Contain", workflow_id=workflow_id)
    )
    task_id = task.id
    await session.refresh(task)
    assert task.response_action_id == action_id
    await WorkflowsManagementService(session, role=svc_role).delete_workflow(
        workflow_id
    )
    lines = await _lines(session, case_id)
    assert lines[-2:] == [
        (
            "task_workflow_changed",
            f"task:{task_id}:workflow",
            str(workflow_id),
            None,
        ),
        ("task_updated", f"task:{task_id}:response_action_id", str(action_id), None),
    ]

    # A user assigned to the case and to a task.
    user = User(
        email=f"audit-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic-unused-password-hash",
        is_active=True,
    )
    session.add(user)
    await session.commit()
    user_id = user.id
    await cases.update_case(case, CaseUpdate(assignee_id=user_id))
    await tasks.update_task(task_id, CaseTaskUpdate(assignee_id=user_id))
    await record_user_unassigned(session, user_id, actor_id=None)
    await session.delete(user)
    await session.commit()
    lines = await _lines(session, case_id)
    assert lines[-2:] == [
        ("assignee_changed", "assignee", str(user_id), None),
        ("task_assignee_changed", f"task:{task_id}:assignee", str(user_id), None),
    ]


async def test_deeply_nested_payloads_are_recorded_as_stubs(
    session: AsyncSession, svc_role: Role
) -> None:
    """A payload too deep for Pydantic still creates, updates and deletes a case.

    Pydantic cannot serialize it, so the snapshot, the patch and the payload
    line store the truncation stub, as for a value that is too large.
    """
    cases = CasesService(session=session, role=svc_role)
    deep: Any = 1
    for _ in range(260):
        deep = {"a": deep}
    created = await cases.create_case(
        _case_create().model_copy(update={"payload": deep})
    )
    created_id = created.id
    snapshot = (await _lines(session, created_id))[0][3]
    _assert_stub(snapshot["payload"])
    await cases.delete_case(created)
    _assert_stub((await _lines(session, created_id))[-1][2]["payload"])

    case = await cases.create_case(_case_create())
    await cases.update_case(case, CaseUpdate(payload=deep))

    event = (await _events(session, case.id))[-1]
    assert event.type == CaseEventType.PAYLOAD_CHANGED
    _assert_stub(event.data["patch"])
    # Too deep to serve back through the API, so the line stores the stub too.
    event_type, field_key, old, new = (await _lines(session, case.id))[-1]
    assert (event_type, field_key, old) == ("payload_changed", "payload", None)
    _assert_stub(new)
    # The feed still reads the event.
    listed = await CaseEventsService(
        session=session, role=svc_role
    ).list_events_with_users(case.id)
    assert listed.events[0].root.type == CaseEventType.PAYLOAD_CHANGED

    # Task inputs and custom field values are kept whole in event data, so a
    # value too deep to serialize becomes the stub there too.
    task_event = TaskUpdatedEvent(
        task_id=uuid.uuid4(),
        title="Contain",
        changes=[FieldDiff(field="default_trigger_values", old=None, new=deep)],
    )
    _assert_stub(task_event.model_dump(mode="json")["changes"][0]["new"])


def _assert_stub(value: Any) -> None:
    """The value is a whole truncation stub: the marker, a SHA-256 and a size."""
    assert set(value) == {"truncated", "sha256", "bytes"}
    assert value["truncated"] is True
    assert len(value["sha256"]) == 64
    int(value["sha256"], 16)
    assert isinstance(value["bytes"], int) and value["bytes"] > 0


async def test_table_delete_takes_the_search_lock_before_the_table(
    session: AsyncSession, svc_role: Role
) -> None:
    """The workspace search lock comes first, as row writes take it."""
    tables = TablesService(session=session, role=svc_role)
    table = await tables.create_table(
        TableCreate(
            name=f"iocs_{uuid.uuid4().hex[:8]}",
            columns=[TableColumnCreate(name="value", type=SqlType.TEXT)],
        )
    )
    await session.commit()
    statements: list[str] = []

    def record(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    connection = (await session.connection()).sync_connection
    assert connection is not None
    event.listen(connection, "before_cursor_execute", record)
    try:
        await CaseTableRowsService(session=session, role=svc_role).record_table_deleted(
            table
        )
    finally:
        event.remove(connection, "before_cursor_execute", record)

    locks = [
        "search" if "pg_advisory_xact_lock(" in s else "table"
        for s in statements
        if "pg_advisory_xact_lock(" in s or "LOCK TABLE" in s
    ]
    assert locks[:2] == ["search", "table"]


async def test_batch_delete_keeps_a_sub_cases_parent_when_the_parent_delete_fails(
    session: AsyncSession, svc_role: Role
) -> None:
    """A parent whose delete rolls back leaves its sub-case's snapshot alone.

    The batch deletes the parent first, then the sub-case. The parent's delete
    fails, so the sub-case still has its parent when it is deleted, and its
    final snapshot must say so.
    """
    cases = CasesService(session=session, role=svc_role)
    parent = await cases.create_case(_case_create())
    child = await cases.create_case(
        _case_create().model_copy(update={"parent_id": parent.id})
    )
    parent_id, child_id = parent.id, child.id

    execute = session.execute

    async def failing_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        is_parent_delete = (
            isinstance(statement, sa.Delete)
            and isinstance(statement.table, sa.Table)
            and statement.table.name == "case"
            and parent_id in statement.compile().params.values()
        )
        if is_parent_delete:
            raise DBAPIError("DELETE", {}, Exception("lock timeout"))
        return await execute(statement, *args, **kwargs)

    with patch.object(session, "execute", side_effect=failing_execute):
        result = await cases.batch_delete_cases([parent_id, child_id])

    assert [item.success for item in result.results] == [False, True]
    assert (
        await session.scalar(sa.select(Case.id).where(Case.id == parent_id))
        == parent_id
    )
    child_lines = await _lines(session, child_id)
    event_type, field_key, deleted_snapshot, _ = child_lines[-1]
    assert (event_type, field_key) == ("case_deleted", "case")
    assert deleted_snapshot["parent_id"] == str(parent_id)
    # The parent's delete rolled back, and with it the line clearing the
    # sub-case's parent; only the line from creating it under the parent stays.
    assert [line for line in child_lines if line[0] == "parent_changed"] == [
        ("parent_changed", "parent", None, str(parent_id))
    ]


async def test_json_equal_tells_booleans_from_numbers() -> None:
    assert not json_equal(1, True)
    assert not json_equal({"flag": [1]}, {"flag": [True]})
    assert json_equal(1, 1.0) and json_equal(Decimal("1.5"), 1.5)
    assert json_equal(CaseStatus.NEW, "new")
    assert json_equal({"a": [1, {"b": None}]}, {"a": [1.0, {"b": None}]})
    assert not json_equal({"a": 1}, [1])
    # Several keys at several levels, so each level's pairs come from its own dicts.
    wide = {"a": 1, "b": {"c": 2, "d": [3, {"e": True, "f": 4}]}, "g": "h"}
    assert json_equal(
        wide, {"g": "h", "b": {"d": [3, {"f": 4, "e": True}], "c": 2}, "a": 1}
    )
    assert not json_equal(wide, {**wide, "b": {"c": 2, "d": [3, {"e": 1, "f": 4}]}})
    assert not json_equal({"x": 1, "y": 2}, {"x": 1, "y": 3})


async def test_payload_change_from_number_to_boolean_is_recorded(
    session: AsyncSession, svc_role: Role
) -> None:
    """Python treats 1 == True; the payload change must still be recorded."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        _case_create().model_copy(update={"payload": {"flag": 1}})
    )
    await cases.update_case(case, CaseUpdate(payload={"flag": True}))
    assert (await _lines(session, case.id))[-1] == (
        "payload_changed",
        "payload",
        {"flag": 1},
        {"flag": True},
    )


async def test_task_delete_snapshots_the_latest_committed_task(
    session: AsyncSession, svc_role: Role
) -> None:
    """A delete whose task object is stale records the task as committed."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(case.id, CaseTaskCreate(title="Isolate host"))
    task_id = task.id
    await session.commit()
    # The session now holds the task as "Isolate host". A write it doesn't
    # see, like another request's, renames it in the database only.
    await tasks.get_task(task_id)
    await session.execute(
        sa.update(CaseTask)
        .where(CaseTask.id == task_id)
        .values(title="Isolate and reimage")
        .execution_options(synchronize_session=False)
    )

    await tasks.delete_task(task_id)
    event_type, field_key, snapshot, _ = (await _lines(session, case.id))[-1]
    assert (event_type, field_key) == ("task_deleted", f"task:{task_id}")
    assert snapshot["title"] == "Isolate and reimage"


async def test_comment_edits_record_the_committed_content(
    session: AsyncSession, svc_role: Role
) -> None:
    """An edit or delete whose comment object is stale records the committed text."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    comments = CaseCommentsService(session=session, role=svc_role)
    comment = await comments.create_comment(
        case, CaseCommentCreate(content="Looks bad")
    )
    comment_id = comment.id
    await session.commit()

    async def edit_behind_its_back(content: str) -> None:
        await session.execute(
            sa.update(CaseComment)
            .where(CaseComment.id == comment_id)
            .values(content=content)
            .execution_options(synchronize_session=False)
        )

    await edit_behind_its_back("Looks worse")
    await comments.update_comment(comment, CaseCommentUpdate(content="Looks fine"))
    await edit_behind_its_back("Looks fine, checked")
    await comments.delete_comment(comment)

    lines = await _lines(session, case.id)
    assert [line[2:] for line in lines if line[1] == f"comment:{comment_id}"][-2:] == [
        ("Looks worse", "Looks fine"),
        ("Looks fine, checked", None),
    ]


async def test_task_update_records_old_values_as_committed(
    session: AsyncSession, svc_role: Role
) -> None:
    """An edit whose task object is stale records the committed old values."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(case.id, CaseTaskCreate(title="Isolate host"))
    task_id = task.id
    await session.commit()
    await tasks.get_task(task_id)
    await session.execute(
        sa.update(CaseTask)
        .where(CaseTask.id == task_id)
        .values(title="Isolate and reimage")
        .execution_options(synchronize_session=False)
    )

    await tasks.update_task(task_id, CaseTaskUpdate(title="Reimage host"))
    event_type, field_key, old, new = (await _lines(session, case.id))[-1]
    assert (event_type, field_key) == ("task_updated", f"task:{task_id}:title")
    assert (old, new) == ("Isolate and reimage", "Reimage host")


async def test_json_type_changes_are_saved_with_their_lines(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace
) -> None:
    """1 → true is recorded as a change, and saved, though Python finds them equal."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        _case_create().model_copy(update={"payload": {"flag": 1}})
    )
    case_id = case.id
    workflow = Workflow(
        title="contain",
        workspace_id=svc_workspace.id,
        description="",
        status="active",
    )
    session.add(workflow)
    await session.flush()
    session.add(
        ResponseAction(
            workspace_id=svc_workspace.id, kind="workflow", workflow_id=workflow.id
        )
    )
    await session.flush()
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(
        case.id,
        CaseTaskCreate(
            title="Isolate host",
            workflow_id=WorkflowUUID.new(workflow.id),
            default_trigger_values={"flag": 1},
        ),
    )
    task_id = task.id
    await session.commit()

    await cases.update_case(case, CaseUpdate(payload={"flag": True}))
    await tasks.update_task(
        task_id, CaseTaskUpdate(default_trigger_values={"flag": True})
    )

    saved = await session.execute(
        sa.select(
            sa.cast(Case.payload, sa.Text),
            sa.cast(CaseTask.default_trigger_values, sa.Text),
        )
        .join(CaseTask, CaseTask.case_id == Case.id)
        .where(Case.id == case_id, CaseTask.id == task_id)
    )
    assert saved.one() == ('{"flag": true}', '{"flag": true}')
    keys = [field_key for _, field_key, _, _ in await _lines(session, case_id)]
    assert "payload" in keys
    assert f"task:{task_id}:default_trigger_values" in keys


async def test_field_edits_lock_the_case_first(
    session: AsyncSession, svc_role: Role
) -> None:
    """A field-only edit locks the case before writing the field row."""
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(CaseFieldCreate(name="hostname", type=SqlType.TEXT))
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(
        _case_create().model_copy(update={"fields": {"hostname": "web-1"}})
    )
    await session.commit()
    statements: list[str] = []

    def record(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    connection = (await session.connection()).sync_connection
    assert connection is not None
    event.listen(connection, "before_cursor_execute", record)
    try:
        await cases.update_case(case, CaseUpdate(fields={"hostname": "web-2"}))
    finally:
        event.remove(connection, "before_cursor_execute", record)

    locks = [
        "case" if 'FROM "case"' in s else "fields"
        for s in statements
        if ('FROM "case"' in s and "FOR UPDATE" in s) or "ON CONFLICT (case_id)" in s
    ]
    assert locks[:2] == ["case", "fields"]


async def test_locked_case_edit_records_old_values_as_committed(
    session: AsyncSession, svc_role: Role
) -> None:
    """An edit that locks the case rereads it, so its old values are committed."""
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(CaseFieldCreate(name="hostname", type=SqlType.TEXT))
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    await session.commit()
    # Another request moves the case on; this session's object keeps NEW.
    await session.execute(
        sa.update(Case)
        .where(Case.id == case.id)
        .values(status=CaseStatus.IN_PROGRESS)
        .execution_options(synchronize_session=False)
    )
    assert case.status == CaseStatus.NEW

    await cases.update_case(
        case, CaseUpdate(fields={"hostname": "web-1"}, status=CaseStatus.CLOSED)
    )
    status_lines = [
        (old, new)
        for _, field_key, old, new in await _lines(session, case.id)
        if field_key == "status"
    ]
    assert status_lines[-1] == ("in_progress", "closed")


async def test_table_delete_follows_a_rename_its_object_missed(
    session: AsyncSession, svc_role: Role
) -> None:
    """A table renamed after it was loaded is still locked, recorded and dropped."""
    cases = CasesService(session=session, role=svc_role)
    case = await cases.create_case(_case_create())
    tables = TablesService(session=session, role=svc_role)
    table = await tables.create_table(
        TableCreate(
            name=f"iocs_{uuid.uuid4().hex[:8]}",
            columns=[TableColumnCreate(name="value", type=SqlType.TEXT)],
        )
    )
    row = await tables.insert_row(table, TableRowInsert(data={"value": "a"}))
    await CaseTableRowsService(session=session, role=svc_role).link_row(
        case=case, params=CaseTableRowLinkCreate(table_id=table.id, row_id=row["id"])
    )
    await session.commit()
    table_id, old_name = table.id, table.name
    # Another request renames it; this session's object keeps the old name.
    new_name = f"{old_name}_v2"
    await session.execute(
        sa.text(
            f"ALTER TABLE {tables._full_table_name(old_name)} "
            f'RENAME TO "{tables._sanitize_identifier(new_name)}"'
        )
    )
    await session.execute(
        sa.update(Table)
        .where(Table.id == table_id)
        .values(name=new_name)
        .execution_options(synchronize_session=False)
    )
    assert table.name == old_name

    await CaseTableRowsService(session=session, role=svc_role).record_table_deleted(
        table
    )
    await tables.delete_table(table)

    assert (await _lines(session, case.id))[-1] == (
        "table_row_unlinked",
        f"row:{table_id}:{row['id']}",
        True,
        False,
    )
    unlinked = (await _events(session, case.id))[-1]
    assert unlinked.data["table_name"] == new_name
    assert await session.scalar(sa.select(Table.id).where(Table.id == table_id)) is None


def test_closure_requirements_detail_wire_json_shape() -> None:
    import orjson

    from tracecat.cases.enums import CaseErrorCode
    from tracecat.cases.schemas import (
        ClosureRequirementsDetail,
        SubCaseClosureRequirementsDetail,
    )

    parent_payload = orjson.loads(
        ClosureRequirementsDetail(
            missing_fields=["root_cause"], missing_dropdowns=["resolution"]
        ).model_dump_json()
    )
    assert parent_payload == {
        "code": CaseErrorCode.CLOSURE_REQUIREMENTS_NOT_MET.value,
        "missing_fields": ["root_cause"],
        "missing_dropdowns": ["resolution"],
    }

    sub_json = SubCaseClosureRequirementsDetail(
        case_id="case-uuid",
        case_short_id="CASE-42",
        missing_fields=["remediation"],
        missing_dropdowns=[],
    ).model_dump_json()
    expected_sub_json = orjson.dumps(
        {
            "code": CaseErrorCode.CLOSURE_REQUIREMENTS_NOT_MET.value,
            "case_id": "case-uuid",
            "case_short_id": "CASE-42",
            "missing_fields": ["remediation"],
            "missing_dropdowns": [],
        }
    ).decode()
    assert sub_json == expected_sub_json
