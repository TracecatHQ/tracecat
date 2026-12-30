"""Export cases from one workspace and import them into another."""

import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.cases.transfer import activities
from tracecat_ee.cases.transfer import tables as t
from tracecat_ee.cases.transfer.bundle import (
    BundleManifest,
    BundleReader,
    BundleSelection,
    BundleWriter,
)
from tracecat_ee.cases.transfer.exporter import CaseExporter, ExportState
from tracecat_ee.cases.transfer.importer import CaseImporter, undo_import
from tracecat_ee.cases.transfer.schemas import (
    CaseExportJobCreate,
    CaseImportJobCreate,
    CaseImportReport,
    CaseImportUploadCreate,
)
from tracecat_ee.cases.transfer.service import CaseTransferService
from tracecat_ee.cases.transfer.storage import transfer_bucket, upload_key
from tracecat_ee.cases.transfer.types import (
    BUNDLE_SCHEMA_VERSION,
    BundleError,
    Row,
    TransferRef,
    TransferTooLargeError,
)

from tests._notification_utils import create_workspace_member
from tracecat import config
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.attachment_storage import attachment_storage_key
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownDefinitionCreate,
    CaseDropdownOptionCreate,
    CaseDropdownValueInput,
)
from tracecat.cases.dropdowns.service import CaseDropdownDefinitionsService
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import (
    CaseCommentCreate,
    CaseCreate,
    CaseFieldCreate,
    CaseTaskCreate,
)
from tracecat.cases.service import (
    CaseCommentsService,
    CaseFieldsService,
    CasesService,
    CaseTasksService,
)
from tracecat.cases.tags.service import CaseTagsService
from tracecat.db.models import (
    AgentSession,
    AgentSessionHistory,
    Base,
    Case,
    CaseAgentSessionInteraction,
    CaseAttachment,
    CaseComment,
    CaseCommentMention,
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDropdownValue,
    CaseEvent,
    CaseEventChange,
    CaseTag,
    CaseTask,
    CaseVersion,
    ChangeSet,
    File,
    ManagedResource,
    OrganizationMembership,
    User,
    Workspace,
)
from tracecat.storage import blob
from tracecat.tables.enums import SqlType
from tracecat.workspace_sync.enums import SyncResourceType

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

CREATED = datetime(2023, 5, 4, 3, 2, 1, 123456, tzinfo=UTC)
UPDATED = datetime(2024, 6, 7, 8, 9, 10, 654321, tzinfo=UTC)
MAX_BYTES = 10 * 1024 * 1024


@pytest.fixture
async def target_role(session: AsyncSession, svc_workspace: Workspace) -> Role:
    workspace = Workspace(
        name="import-target", organization_id=svc_workspace.organization_id
    )
    session.add(workspace)
    await session.commit()
    return Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


async def _backdate(
    session: AsyncSession, model: type[Base], row_id: uuid.UUID
) -> None:
    table = sa.table(
        model.__tablename__,
        sa.column("id"),
        sa.column("created_at"),
        sa.column("updated_at"),
    )
    await session.execute(
        sa.update(table)
        .where(table.c.id == row_id)
        .values(created_at=CREATED, updated_at=UPDATED)
    )


@pytest.fixture
async def source_case(session: AsyncSession, svc_role: Role) -> Case:
    """A case with a comment, a task and a tag, all dated in the past."""
    case = await CasesService(session, svc_role).create_case(
        CaseCreate(
            summary="Suspicious login",
            description="Sign-in from a new country",
            status=CaseStatus.NEW,
            priority=CasePriority.HIGH,
            severity=CaseSeverity.MEDIUM,
        )
    )
    comment = await CaseCommentsService(session, svc_role).create_comment(
        case, CaseCommentCreate(content="Confirmed with the user")
    )
    task = await CaseTasksService(session, svc_role).create_task(
        case.id, CaseTaskCreate(title="Reset credentials")
    )
    await CaseTagsService(session, svc_role).add_case_tag(
        case.id, "phishing", create_if_missing=True
    )
    for model, row_id in (
        (Case, case.id),
        (CaseComment, comment.id),
        (CaseTask, task.id),
    ):
        await _backdate(session, model, row_id)
    await session.commit()
    await session.refresh(case)
    return case


async def _export(
    session: AsyncSession, role: Role, directory: Path, *, sessions: bool = False
) -> Path:
    params = CaseExportJobCreate(
        include_attachment_bytes=False, include_sessions=sessions
    )
    cutoff = datetime.now(UTC)
    exporter = CaseExporter(session, role)
    tables = [table for table in t.TABLES if sessions or table not in t.SESSION_TABLES]
    writer = BundleWriter(directory / "export", format="parquet", tables=tables)
    state = ExportState()
    while await exporter.export_batch(writer, params, cutoff, state):
        pass
    await exporter.write_definitions(writer, state)
    assert state.cases == 1
    assert role.organization_id is not None
    assert role.workspace_id is not None
    output = directory / "bundle.zip"
    writer.finish(
        output,
        BundleManifest(
            schema_version=BUNDLE_SCHEMA_VERSION,
            format="parquet",
            tracecat_version="test",
            source_organization_id=role.organization_id,
            source_workspace_id=role.workspace_id,
            export_job_id=uuid.uuid4(),
            exported_by=role.user_id,
            exported_at=cutoff,
            selection=BundleSelection(cutoff=cutoff),
            include_sessions=sessions,
            include_attachment_bytes=False,
            files={},
        ),
    )
    return output


@pytest.fixture
async def bundle(
    session: AsyncSession, svc_role: Role, source_case: Case, tmp_path: Path
) -> Path:
    return await _export(session, svc_role, tmp_path)


@pytest.fixture
async def reader(bundle: Path, tmp_path: Path) -> AsyncIterator[BundleReader]:
    work = tmp_path / "import"
    work.mkdir()
    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as opened:
        yield opened


async def _import(
    session: AsyncSession,
    role: Role,
    reader: BundleReader,
    job_id: uuid.UUID,
    **params: object,
) -> CaseImportReport:
    async def progress(stage: str, cases: int) -> None:
        return None

    importer = CaseImporter(
        session,
        role,
        reader=reader,
        job_id=job_id,
        params=CaseImportJobCreate.model_validate(
            {"upload_id": uuid.uuid4(), "dry_run": False, **params}
        ),
        progress=progress,
    )
    report = await importer.run()
    await session.flush()
    return report


async def _cases(session: AsyncSession, role: Role) -> list[Case]:
    result = await session.scalars(
        select(Case)
        .where(Case.workspace_id == role.workspace_id)
        .execution_options(populate_existing=True)
    )
    return list(result.all())


async def test_import_keeps_timestamps_and_everything_the_case_owns(
    session: AsyncSession, target_role: Role, source_case: Case, reader: BundleReader
) -> None:
    job_id = uuid.uuid4()

    report = await _import(session, target_role, reader, job_id)

    [case] = await _cases(session, target_role)
    assert report.cases_imported == 1
    assert case.id != source_case.id
    assert case.source_case_id == source_case.id
    assert case.import_job_id == job_id
    assert case.case_number == source_case.case_number
    assert case.summary == "Suspicious login"
    assert case.created_at == CREATED
    assert case.updated_at == UPDATED

    [comment] = (
        await session.scalars(select(CaseComment).where(CaseComment.case_id == case.id))
    ).all()
    assert comment.content == "Confirmed with the user"
    assert (comment.created_at, comment.updated_at) == (CREATED, UPDATED)
    [task] = (
        await session.scalars(select(CaseTask).where(CaseTask.case_id == case.id))
    ).all()
    assert task.title == "Reset credentials"
    assert (task.created_at, task.updated_at) == (CREATED, UPDATED)

    source_events = (
        await session.execute(
            select(CaseEvent.type, CaseEvent.created_at)
            .where(CaseEvent.case_id == source_case.id)
            .order_by(CaseEvent.created_at, CaseEvent.type)
        )
    ).all()
    events = (
        await session.execute(
            select(CaseEvent.type, CaseEvent.created_at)
            .where(CaseEvent.case_id == case.id)
            .order_by(CaseEvent.created_at, CaseEvent.type)
        )
    ).all()
    assert source_events
    assert events == source_events

    tags = (
        await session.scalars(
            select(CaseTag.name).where(CaseTag.workspace_id == target_role.workspace_id)
        )
    ).all()
    assert tags == ["phishing"]


async def test_dry_run_reports_without_writing(
    session: AsyncSession, target_role: Role, reader: BundleReader
) -> None:
    report = await _import(session, target_role, reader, uuid.uuid4(), dry_run=True)

    assert report.dry_run
    assert report.cases_in_bundle == 1
    assert report.cases_imported == 1
    assert await _cases(session, target_role) == []


async def test_importing_the_same_bundle_twice_adds_nothing(
    session: AsyncSession, target_role: Role, reader: BundleReader
) -> None:
    await _import(session, target_role, reader, uuid.uuid4())

    again = await _import(session, target_role, reader, uuid.uuid4())

    assert again.cases_imported == 0
    assert again.cases_skipped == 1
    assert len(await _cases(session, target_role)) == 1


async def test_case_number_clash_fails_unless_renumbering(
    session: AsyncSession, svc_role: Role, source_case: Case, reader: BundleReader
) -> None:
    # Importing back into the source workspace: the number is taken there.
    with pytest.raises(BundleError, match="Case numbers"):
        async with session.begin_nested():
            await _import(session, svc_role, reader, uuid.uuid4())

    report = await _import(
        session, svc_role, reader, uuid.uuid4(), on_case_number_conflict="renumber"
    )

    assert report.cases_imported == 1
    assert report.cases_renumbered == 1
    numbers = sorted(case.case_number for case in await _cases(session, svc_role))
    assert len(set(numbers)) == 2
    assert source_case.case_number in numbers


async def test_undo_deletes_only_the_cases_the_import_created(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    source_case: Case,
    reader: BundleReader,
) -> None:
    assert target_role.workspace_id is not None
    job_id = uuid.uuid4()
    await _import(session, target_role, reader, job_id)

    deleted = await undo_import(session, target_role.workspace_id, job_id)

    assert deleted == 1
    assert await _cases(session, target_role) == []
    assert [case.id for case in await _cases(session, svc_role)] == [source_case.id]
    left = await session.scalars(
        select(ChangeSet.id).where(ChangeSet.workspace_id == target_role.workspace_id)
    )
    assert left.all() == []
    assert await undo_import(session, target_role.workspace_id, job_id) == 0


async def test_imported_chat_sessions_keep_their_history_and_are_locked(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    source_case: Case,
    tmp_path: Path,
) -> None:
    chat = AgentSession(
        workspace_id=svc_role.workspace_id,
        title="Triage chat",
        entity_type=AgentSessionEntity.CASE.value,
        entity_id=source_case.id,
        harness_type="claude_code",
        # Runtime state that must not travel with the bundle.
        curr_run_id=uuid.uuid4(),
        last_stream_id="1-0",
    )
    session.add(chat)
    await session.flush()
    for text in ("Is this login malicious?", "It matches a known VPN range."):
        session.add(
            AgentSessionHistory(
                workspace_id=svc_role.workspace_id,
                session_id=chat.id,
                content={"text": text},
                kind="chat-message",
            )
        )
        await session.flush()
    await _backdate(session, AgentSession, chat.id)
    await session.commit()
    work = tmp_path / "import"
    work.mkdir()
    bundle = await _export(session, svc_role, tmp_path, sessions=True)

    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as opened:
        report = await _import(session, target_role, opened, uuid.uuid4())

    assert report.sessions_imported == 1
    [imported] = (
        await session.scalars(
            select(AgentSession).where(
                AgentSession.workspace_id == target_role.workspace_id
            )
        )
    ).all()
    assert imported.title == "Triage chat"
    assert imported.imported_at is not None
    assert imported.curr_run_id is None
    assert imported.last_stream_id is None
    assert (imported.created_at, imported.updated_at) == (CREATED, UPDATED)
    history = (
        await session.scalars(
            select(AgentSessionHistory.content)
            .where(AgentSessionHistory.session_id == imported.id)
            .order_by(AgentSessionHistory.surrogate_id)
        )
    ).all()
    assert history == [
        {"text": "Is this login malicious?"},
        {"text": "It matches a known VPN range."},
    ]
    # The case chat panel finds sessions through this association.
    [linked_case_id] = (
        await session.scalars(
            select(CaseAgentSessionInteraction.case_id).where(
                CaseAgentSessionInteraction.agent_session_id == imported.id
            )
        )
    ).all()
    assert linked_case_id == imported.entity_id


async def test_authors_match_organization_members_without_workspace_membership(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    source_case: Case,
    tmp_path: Path,
) -> None:
    assert svc_role.organization_id is not None
    member = User(
        id=uuid.uuid4(),
        email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    outsider = User(
        id=uuid.uuid4(),
        email=f"former-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    session.add_all([member, outsider])
    await session.flush()
    # In the organization, but in no workspace.
    session.add(
        OrganizationMembership(
            user_id=member.id, organization_id=svc_role.organization_id
        )
    )
    [comment] = (
        await session.scalars(
            select(CaseComment).where(CaseComment.case_id == source_case.id)
        )
    ).all()
    await session.execute(
        sa.update(Case)
        .where(Case.id == source_case.id)
        .values(assignee_id=outsider.id, updated_at=UPDATED)
    )
    await session.execute(
        sa.update(CaseComment)
        .where(CaseComment.id == comment.id)
        .values(user_id=member.id, updated_at=UPDATED)
    )
    await session.commit()
    work = tmp_path / "import"
    work.mkdir()
    bundle = await _export(session, svc_role, tmp_path)

    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as opened:
        report = await _import(session, target_role, opened, uuid.uuid4())

    [imported_case] = await _cases(session, target_role)
    [imported_comment] = (
        await session.scalars(
            select(CaseComment).where(CaseComment.case_id == imported_case.id)
        )
    ).all()
    assert imported_comment.user_id == member.id
    assert imported_case.assignee_id is None
    assert report.users_unmatched == 1
    assert any(issue.code == "user_unmatched" for issue in report.issues)


async def test_a_member_named_only_in_a_mention_keeps_the_mention(
    session: AsyncSession,
    svc_role: Role,
    svc_workspace: Workspace,
    target_role: Role,
    source_case: Case,
    tmp_path: Path,
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    await CaseCommentsService(session, svc_role).create_comment(
        source_case,
        CaseCommentCreate(content=f"[@Analyst](mention://user/{member.id}) look"),
    )
    work = tmp_path / "import"
    work.mkdir()
    bundle = await _export(session, svc_role, tmp_path)

    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as opened:
        report = await _import(session, target_role, opened, uuid.uuid4())

    assert not any(issue.code == "mention_dropped" for issue in report.issues)
    [imported_case] = await _cases(session, target_role)
    [mention] = (
        await session.scalars(
            select(CaseCommentMention).where(
                CaseCommentMention.case_id == imported_case.id
            )
        )
    ).all()
    assert mention.target_id == member.id


async def test_history_keeps_its_actors_and_names_ids_of_the_target_workspace(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    source_case: Case,
    tmp_path: Path,
) -> None:
    assert svc_role.organization_id is not None
    member = User(
        id=uuid.uuid4(),
        email=f"analyst-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    session.add(member)
    await session.flush()
    session.add(
        OrganizationMembership(
            user_id=member.id, organization_id=svc_role.organization_id
        )
    )
    # The bundle user gets a different ID in the target: match is by email.
    source_user_id = uuid.uuid4()
    agent_session_id = uuid.uuid4()
    change_set = ChangeSet(
        workspace_id=svc_role.workspace_id,
        actor_type="agent",
        actor_id=agent_session_id,
        on_behalf_of_user_id=member.id,
        via="mcp",
    )
    session.add(change_set)
    await session.flush()
    event = CaseEvent(
        workspace_id=svc_role.workspace_id,
        case_id=source_case.id,
        type="parent_changed",
        data={"old": None, "new": str(source_case.id), "by": str(source_user_id)},
        change_set_id=change_set.id,
    )
    session.add(event)
    await session.flush()
    session.add(
        CaseEventChange(
            workspace_id=svc_role.workspace_id,
            case_id=source_case.id,
            event_id=event.id,
            change_set_id=change_set.id,
            field_key=f"sub_case:{source_case.id}",
            old_value=None,
            new_value={"assignee_id": str(member.id)},
        )
    )
    await session.commit()
    work = tmp_path / "import"
    work.mkdir()
    bundle = await _export(session, svc_role, tmp_path)

    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as opened:
        await _import(session, target_role, opened, uuid.uuid4())

    [imported_case] = await _cases(session, target_role)
    [line] = (
        await session.scalars(
            select(CaseEventChange).where(
                CaseEventChange.case_id == imported_case.id,
                CaseEventChange.field_key == f"sub_case:{imported_case.id}",
            )
        )
    ).all()
    assert line.new_value == {"assignee_id": str(member.id)}
    [imported_event] = (
        await session.scalars(select(CaseEvent).where(CaseEvent.id == line.event_id))
    ).all()
    assert imported_event.data["new"] == str(imported_case.id)
    # An ID that names nothing in the bundle is left as it was.
    assert imported_event.data["by"] == str(source_user_id)
    [actor] = (
        await session.scalars(
            select(ChangeSet).where(
                ChangeSet.workspace_id == target_role.workspace_id,
                ChangeSet.id == line.change_set_id,
            )
        )
    ).all()
    assert actor.id == imported_event.change_set_id != change_set.id
    assert (actor.actor_type, actor.via) == ("agent", "mcp")
    # The agent's chat is not in the bundle, so there is no session to name.
    assert actor.actor_id is None
    assert actor.on_behalf_of_user_id == member.id


@pytest.fixture
async def typed_case(session: AsyncSession, svc_role: Role) -> Case:
    """A case with a custom field value and a dropdown value."""
    await CaseFieldsService(session, svc_role).create_field(
        CaseFieldCreate(name="asset", display_name="Asset", type=SqlType.TEXT)
    )
    await CaseFieldsService(session, svc_role).create_field(
        CaseFieldCreate(
            name="score", type=SqlType.INTEGER, default=3, required_on_closure=True
        )
    )
    await CaseDropdownDefinitionsService(session, svc_role).create_definition(
        CaseDropdownDefinitionCreate(
            name="Environment",
            ref="environment",
            required_on_closure=True,
            options=[CaseDropdownOptionCreate(label="Production", ref="production")],
        )
    )
    case = await CasesService(session, svc_role).create_case(
        CaseCreate(
            summary="Reported email",
            description="Forwarded by the user",
            status=CaseStatus.NEW,
            priority=CasePriority.HIGH,
            severity=CaseSeverity.MEDIUM,
            fields={"asset": "host-1"},
            dropdown_values=[
                CaseDropdownValueInput(
                    definition_ref="environment", option_ref="production"
                )
            ],
        )
    )
    await session.commit()
    return case


async def test_import_creates_missing_field_and_dropdown(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    typed_case: Case,
    tmp_path: Path,
) -> None:
    source_fields = CaseFieldsService(session, svc_role)
    field_times = (
        datetime(2021, 3, 4, 5, 6, 7, 891, UTC),
        datetime(2022, 1, 2, tzinfo=UTC),
    )
    await source_fields.set_row_timestamps(
        await source_fields.ensure_workspace_row(typed_case.id),
        created_at=field_times[0],
        updated_at=field_times[1],
    )
    bundle = await _export(session, svc_role, tmp_path)
    work = tmp_path / "import"
    work.mkdir()
    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as reader:
        check = await _import(session, target_role, reader, uuid.uuid4(), dry_run=True)
        fields = CaseFieldsService(session, target_role)
        assert await fields.list_field_definitions() == []
        created = {issue.code for issue in check.issues}
        assert {"field_created", "dropdown_created"} <= created
        assert "field_unmatched" not in created

        report = await _import(session, target_role, reader, uuid.uuid4())
        await _import(session, target_role, reader, uuid.uuid4())

    assert {issue.code for issue in report.issues} == {
        "field_created",
        "dropdown_created",
    }
    [case] = await _cases(session, target_role)
    # Routes take version 4 IDs only.
    assert case.id.version == 4
    values = await fields.batch_get_all_fields([case.id])
    assert values[case.id]["asset"] == "host-1"
    times = await fields.batch_get_row_timestamps([case.id])
    assert times[case.id] == field_times
    source = await CaseFieldsService(session, svc_role).list_field_definitions()
    created_fields = await fields.list_field_definitions()
    assert [
        (f.name, f.display_name, f.type, f.default, f.required_on_closure)
        for f in created_fields
        if not f.reserved
    ] == [
        (f.name, f.display_name, f.type, f.default, f.required_on_closure)
        for f in source
        if not f.reserved
    ]
    assert values[case.id]["score"] == 3
    required = await session.scalars(
        select(CaseDropdownDefinition.required_on_closure).where(
            CaseDropdownDefinition.workspace_id == target_role.workspace_id
        )
    )
    assert required.all() == [True]
    labels = await session.execute(
        select(CaseDropdownDefinition.name, CaseDropdownOption.label)
        .join(
            CaseDropdownValue,
            CaseDropdownValue.definition_id == CaseDropdownDefinition.id,
        )
        .join(CaseDropdownOption, CaseDropdownOption.id == CaseDropdownValue.option_id)
        .where(CaseDropdownValue.case_id == case.id)
    )
    assert labels.tuples().all() == [("Environment", "Production")]


async def test_history_names_dropdowns_tags_and_comments_of_the_target_workspace(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    typed_case: Case,
    tmp_path: Path,
) -> None:
    comment = await CaseCommentsService(session, svc_role).create_comment(
        typed_case, CaseCommentCreate(content="Checked the host")
    )
    await CaseTagsService(session, svc_role).add_case_tag(
        typed_case.id, "phishing", create_if_missing=True
    )

    async def ids(role: Role) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        [(definition_id, option_id)] = (
            await session.execute(
                select(CaseDropdownDefinition.id, CaseDropdownOption.id)
                .join(
                    CaseDropdownOption,
                    CaseDropdownOption.definition_id == CaseDropdownDefinition.id,
                )
                .where(CaseDropdownDefinition.workspace_id == role.workspace_id)
            )
        ).tuples()
        [tag_id] = (
            await session.scalars(
                select(CaseTag.id).where(CaseTag.workspace_id == role.workspace_id)
            )
        ).all()
        return definition_id, option_id, tag_id

    definition_id, option_id, tag_id = await ids(svc_role)
    version = CaseVersion(
        workspace_id=svc_role.workspace_id,
        case_id=typed_case.id,
        field="summary",
        version=99,
        content="An older title",
    )
    session.add(version)
    await session.flush()
    event = CaseEvent(
        workspace_id=svc_role.workspace_id,
        case_id=typed_case.id,
        type="dropdown_value_changed",
        data={
            "definition_id": str(definition_id),
            "option_id": str(option_id),
            "version_id": str(version.id),
        },
    )
    session.add(event)
    await session.flush()
    for key, new_value in (
        (f"dropdown:{definition_id}", str(option_id)),
        (f"tag:{tag_id}", True),
        (f"comment:{comment.id}", "Checked the host"),
    ):
        session.add(
            CaseEventChange(
                workspace_id=svc_role.workspace_id,
                case_id=typed_case.id,
                event_id=event.id,
                field_key=key,
                old_value=None,
                new_value=new_value,
            )
        )
    await session.commit()
    bundle = await _export(session, svc_role, tmp_path)
    work = tmp_path / "import"
    work.mkdir()

    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as reader:
        await _import(session, target_role, reader, uuid.uuid4())

    [case] = await _cases(session, target_role)
    local_definition, local_option, local_tag = await ids(target_role)
    [local_comment] = (
        await session.scalars(
            select(CaseComment.id).where(CaseComment.case_id == case.id)
        )
    ).all()
    assert {definition_id, option_id, tag_id, comment.id}.isdisjoint(
        {local_definition, local_option, local_tag, local_comment}
    )
    [imported_event] = (
        await session.scalars(
            select(CaseEvent).where(
                CaseEvent.case_id == case.id,
                CaseEvent.type == "dropdown_value_changed",
                CaseEvent.data["option_id"].astext == str(local_option),
            )
        )
    ).all()
    assert imported_event.data["definition_id"] == str(local_definition)
    local_version = await session.scalar(
        select(CaseVersion.id).where(
            CaseVersion.case_id == case.id, CaseVersion.version == 99
        )
    )
    assert local_version != version.id
    assert imported_event.data["version_id"] == str(local_version)
    lines = await session.execute(
        select(CaseEventChange.field_key, CaseEventChange.new_value).where(
            CaseEventChange.event_id == imported_event.id
        )
    )
    assert dict(lines.tuples().all()) == {
        f"dropdown:{local_definition}": str(local_option),
        f"tag:{local_tag}": True,
        f"comment:{local_comment}": "Checked the host",
    }


async def test_reimport_matches_a_renamed_dropdown_and_skips_a_managed_one(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    typed_case: Case,
    tmp_path: Path,
) -> None:
    bundle = await _export(session, svc_role, tmp_path)
    work = tmp_path / "import"
    work.mkdir()
    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as reader:
        job_id = uuid.uuid4()
        await _import(session, target_role, reader, job_id)
        [definition] = (
            await session.scalars(
                select(CaseDropdownDefinition).where(
                    CaseDropdownDefinition.workspace_id == target_role.workspace_id
                )
            )
        ).all()
        definition.ref = "env"
        [option] = (
            await session.scalars(
                select(CaseDropdownOption).where(
                    CaseDropdownOption.definition_id == definition.id
                )
            )
        ).all()
        option.ref = "prod"
        await session.commit()
        await _import(session, target_role, reader, uuid.uuid4())
        options = await session.scalars(
            select(CaseDropdownOption.ref).where(
                CaseDropdownOption.definition_id == definition.id
            )
        )
        assert options.all() == ["prod"]

        # A dropdown Git sync manages gets no options from a bundle.
        await session.delete(option)
        definition.ref = "environment"
        session.add(
            ManagedResource(
                workspace_id=target_role.workspace_id,
                resource_type=SyncResourceType.CASE_DROPDOWN.value,
                local_id=definition.id,
                source_id="environment",
                source_path="case_dropdowns/environment.yml",
                deployed_tag="v1",
                deployed_commit_sha="0" * 40,
            )
        )
        await session.commit()
        assert target_role.workspace_id is not None
        await undo_import(session, target_role.workspace_id, job_id)
        report = await _import(session, target_role, reader, uuid.uuid4())
    assert "dropdown_unmatched" in {issue.code for issue in report.issues}
    remaining = await session.scalars(
        select(CaseDropdownOption.id).where(
            CaseDropdownOption.definition_id == definition.id
        )
    )
    assert remaining.all() == []


@pytest.mark.usefixtures("workflow_bucket")
async def test_upload_link_takes_the_bundle_straight_to_storage(
    session: AsyncSession,
    svc_role: Role,
    bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def entitled(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(CaseTransferService, "require_entitlement", entitled)
    service = CaseTransferService(session, svc_role)
    content = bundle.read_bytes()
    upload = await service.create_upload(CaseImportUploadCreate(size=len(content)))
    with pytest.raises(TransferTooLargeError):
        await service.create_upload(
            CaseImportUploadCreate(
                size=config.TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES + 1
            )
        )

    async with httpx.AsyncClient() as client:
        unsigned_type = await client.put(
            upload.upload_url,
            content=b"x" * len(content),
            headers={"Content-Type": "text/plain"},
        )
        unsigned_size = await client.put(
            upload.upload_url, content=content + b"x", headers=upload.headers
        )
        response = await client.put(
            upload.upload_url, content=content, headers=upload.headers
        )

    assert unsigned_type.status_code == 403
    assert unsigned_size.status_code == 403
    assert response.status_code == 200
    assert svc_role.workspace_id is not None
    key = upload_key(svc_role.workspace_id, upload.upload_id)
    assert await blob.download_file(key, transfer_bucket()) == content


@pytest.mark.usefixtures("workflow_bucket")
async def test_upload_is_deleted_when_its_import_no_longer_needs_it(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert svc_role.workspace_id is not None
    service = CaseTransferService(session, svc_role)
    key = upload_key(svc_role.workspace_id, uuid.uuid4())
    await blob.upload_file(b"bundle", key, transfer_bucket(), "application/zip")
    job = await service._create("import", {"upload_id": str(uuid.uuid4())})
    job.artifact_key = key
    await session.commit()

    @asynccontextmanager
    async def job_service(
        ref: TransferRef, scope: str | None = None
    ) -> AsyncIterator[CaseTransferService]:
        yield service

    monkeypatch.setattr(activities, "_job_service", job_service)
    await activities._drop_upload(TransferRef(job.id, svc_role))

    assert not await blob.file_exists(key, transfer_bucket())
    await session.refresh(job)
    assert job.artifact_key is None


async def test_bundle_cannot_set_the_columns_of_a_field_row(
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    typed_case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = await _export(session, svc_role, tmp_path)
    work = tmp_path / "import"
    work.mkdir()
    other_case = uuid.uuid4()
    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as reader:
        read = reader.read

        def hostile(table: str, *, batch_size: int = 500) -> Iterator[list[Row]]:
            for batch in read(table, batch_size=batch_size):
                if table == "case_field_values":
                    for row in batch:
                        row["values"] = {**row["values"], "case_id": str(other_case)}
                yield batch

        monkeypatch.setattr(reader, "read", hostile)
        report = await _import(session, target_role, reader, uuid.uuid4())

    unmatched = [issue for issue in report.issues if issue.code == "field_unmatched"]
    assert [issue.examples for issue in unmatched] == [["case_id"]]
    [case] = await _cases(session, target_role)
    fields = CaseFieldsService(session, target_role)
    assert (await fields.batch_get_all_fields([case.id]))[case.id]["asset"] == "host-1"


@pytest.mark.parametrize("sha256", ["", None], ids=["empty", "null"])
async def test_attachment_row_without_a_hash_is_reported_as_missing(
    sha256: str | None,
    session: AsyncSession,
    svc_role: Role,
    target_role: Role,
    source_case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file = File(
        workspace_id=svc_role.workspace_id,
        sha256="a" * 64,
        name="notes.txt",
        content_type="text/plain",
        size=5,
    )
    session.add(file)
    await session.flush()
    session.add(CaseAttachment(case_id=source_case.id, file_id=file.id))
    await session.flush()
    bundle = await _export(session, svc_role, tmp_path)
    work = tmp_path / "import"
    work.mkdir()
    with BundleReader(bundle, work, max_bytes=MAX_BYTES) as reader:
        read = reader.read

        def hostile(table: str, *, batch_size: int = 500) -> Iterator[list[Row]]:
            for batch in read(table, batch_size=batch_size):
                if table == t.CASE_ATTACHMENTS.name:
                    for row in batch:
                        row["sha256"] = sha256
                yield batch

        monkeypatch.setattr(reader, "read", hostile)
        report = await _import(session, target_role, reader, uuid.uuid4())

    codes = [issue.code for issue in report.issues]
    assert "attachment_bytes_missing" in codes


async def test_export_reads_attachment_bytes_from_the_files_storage_path(
    session: AsyncSession, svc_role: Role, tmp_path: Path
) -> None:
    content = b"stored under the workspace path"
    sha256 = hashlib.sha256(content).hexdigest()
    file = File(
        workspace_id=svc_role.workspace_id,
        sha256=sha256,
        name="notes.txt",
        content_type="text/plain",
        size=len(content),
        uses_workspace_path=True,
    )
    session.add(file)
    await session.flush()
    await blob.upload_file(
        content=content,
        key=attachment_storage_key(file),
        bucket=config.TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS,
        content_type="text/plain",
    )
    writer = BundleWriter(tmp_path / "export", format="parquet", tables=t.TABLES)
    state = ExportState()

    await CaseExporter(session, svc_role)._copy_attachments(
        writer, [{"file_id": file.id, "sha256": sha256, "file_deleted_at": None}], state
    )

    assert writer.has_attachment(sha256)
    assert state.missing_attachments == 0
