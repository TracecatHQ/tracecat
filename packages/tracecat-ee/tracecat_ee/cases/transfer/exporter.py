"""Write the cases of a workspace to a bundle, one bounded batch at a time."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.cases.rows.hydration import CaseRowHydrator
from tracecat.cases.service import CaseFieldsService
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    AgentSession,
    AgentSessionHistory,
    Case,
    CaseAttachment,
    CaseComment,
    CaseCommentMention,
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDropdownValue,
    CaseEvent,
    CaseEventChange,
    CaseTableRow,
    CaseTag,
    CaseTagLink,
    CaseTask,
    CaseTaskRun,
    CaseType,
    CaseTypeVersion,
    CaseVersion,
    ChangeSet,
    File,
    ResponseAction,
    User,
)
from tracecat.service import BaseWorkspaceService
from tracecat.storage import blob
from tracecat_ee.cases.transfer import tables as t
from tracecat_ee.cases.transfer.bundle import BundleWriter
from tracecat_ee.cases.transfer.schemas import CaseExportJobCreate
from tracecat_ee.cases.transfer.types import BundleError, Row, TableSpec

EXPORT_BATCH_SIZE = 1_000


def _portable(definition: object, action_refs: dict[str, str]) -> object:
    """A stored case type definition with its response actions named by ref.

    A version stores response action IDs, which mean nothing in another
    workspace.
    """
    match definition:
        case dict():
            return {
                key: action_refs.get(value, value)
                if key == "response_action" and isinstance(value, str)
                else _portable(value, action_refs)
                for key, value in definition.items()
            }
        case list():
            return [_portable(item, action_refs) for item in definition]
        case _:
            return definition


_HISTORY_BATCH_SIZE = 500
_ID_CHUNK = 500


@dataclass(slots=True)
class ExportState:
    """What an export has seen so far, carried from one batch to the next."""

    cursor: tuple[datetime, uuid.UUID] | None = None
    cases: int = 0
    user_ids: set[uuid.UUID] = field(default_factory=set)
    case_type_version_ids: set[uuid.UUID] = field(default_factory=set)
    missing_attachments: int = 0
    attachment_bytes: int = 0
    change_set_ids: set[uuid.UUID] = field(default_factory=set)
    max_attachment_bytes: int | None = None


def _window(
    workspace_id: uuid.UUID, params: CaseExportJobCreate, cutoff: datetime
) -> list[sa.ColumnElement[bool]]:
    """Conditions selecting the cases of an export, frozen at its cutoff."""
    conditions: list[sa.ColumnElement[bool]] = [
        Case.workspace_id == workspace_id,
        Case.created_at <= cutoff,
    ]
    if params.created_after is not None:
        conditions.append(Case.created_at >= params.created_after)
    if params.created_before is not None:
        conditions.append(Case.created_at < params.created_before)
    return conditions


class CaseExporter(BaseWorkspaceService):
    """Reads case data of one workspace for a bundle."""

    service_name = "case_exporter"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self._bucket = config.TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS

    async def count_cases(self, params: CaseExportJobCreate, cutoff: datetime) -> int:
        """Number of cases the export selects."""
        statement = (
            select(sa.func.count())
            .select_from(Case)
            .where(*_window(self.workspace_id, params, cutoff))
        )
        return await self.session.scalar(statement) or 0

    async def _rows(self, spec: TableSpec, statement: sa.Select[Any]) -> list[Row]:
        """Run a statement whose columns are in the table's column order."""
        names = [column.name for column in spec.columns]
        result = await self.session.execute(statement)
        return [dict(zip(names, row, strict=True)) for row in result.tuples().all()]

    def _collect_users(
        self, spec: TableSpec, rows: Sequence[Row], state: ExportState
    ) -> None:
        for column in spec.columns:
            if column.ref != "user":
                continue
            for row in rows:
                if isinstance(user_id := row.get(column.name), uuid.UUID):
                    state.user_ids.add(user_id)

    async def _write(
        self,
        writer: BundleWriter,
        spec: TableSpec,
        statement: sa.Select[Any],
        state: ExportState,
    ) -> list[Row]:
        rows = await self._rows(spec, statement)
        self._collect_users(spec, rows, state)
        writer.write(spec.name, rows)
        return rows

    async def export_batch(
        self,
        writer: BundleWriter,
        params: CaseExportJobCreate,
        cutoff: datetime,
        state: ExportState,
    ) -> bool:
        """Write the next batch of cases and everything they own.

        Returns:
            False once no case is left.
        """
        ws = self.workspace_id
        statement = (
            select(
                Case.id,
                Case.case_number,
                Case.summary,
                Case.description,
                Case.priority,
                Case.severity,
                Case.status,
                Case.verdict,
                Case.payload,
                Case.assignee_id,
                Case.parent_id,
                Case.case_type_version_id,
                CaseType.ref,
                CaseTypeVersion.version,
                Case.created_at,
                Case.updated_at,
            )
            .outerjoin(CaseTypeVersion, CaseTypeVersion.id == Case.case_type_version_id)
            .outerjoin(CaseType, CaseType.id == CaseTypeVersion.case_type_id)
            .where(*_window(ws, params, cutoff))
            .order_by(Case.created_at.asc(), Case.id.asc())
            .limit(EXPORT_BATCH_SIZE)
        )
        if state.cursor is not None:
            statement = statement.where(
                sa.tuple_(Case.created_at, Case.id)
                > sa.tuple_(sa.literal(state.cursor[0]), sa.literal(state.cursor[1]))
            )
        cases = await self._write(writer, t.CASES, statement, state)
        if not cases:
            return False
        last = cases[-1]
        created_at, case_id = last["created_at"], last["id"]
        if not isinstance(created_at, datetime) or not isinstance(case_id, uuid.UUID):
            raise BundleError("A case row has no cursor")
        state.cursor = (created_at, case_id)
        state.cases += len(cases)
        ids = [row["id"] for row in cases if isinstance(row["id"], uuid.UUID)]
        for row in cases:
            if isinstance(version_id := row["case_type_version_id"], uuid.UUID):
                state.case_type_version_ids.add(version_id)

        fields = await CaseFieldsService(self.session, self.role).batch_get_all_fields(
            ids
        )
        writer.write(
            t.CASE_FIELD_VALUES.name,
            [
                {"case_id": case_id, "values": values}
                for case_id, values in fields.items()
                if values
            ],
        )
        await self._write(
            writer,
            t.CASE_TAGS,
            select(
                CaseTagLink.case_id,
                CaseTag.id,
                CaseTag.ref,
                CaseTag.name,
                CaseTag.color,
            )
            .join(CaseTag, CaseTag.id == CaseTagLink.tag_id)
            .where(CaseTagLink.case_id.in_(ids), CaseTag.workspace_id == ws)
            .order_by(CaseTagLink.case_id, CaseTag.ref),
            state,
        )
        await self._write(
            writer,
            t.CASE_DROPDOWN_VALUES,
            select(
                CaseDropdownValue.id,
                CaseDropdownValue.case_id,
                CaseDropdownValue.definition_id,
                CaseDropdownDefinition.ref,
                CaseDropdownDefinition.name,
                CaseDropdownValue.option_id,
                CaseDropdownOption.ref,
                CaseDropdownOption.label,
            )
            .join(
                CaseDropdownDefinition,
                CaseDropdownDefinition.id == CaseDropdownValue.definition_id,
            )
            .outerjoin(
                CaseDropdownOption, CaseDropdownOption.id == CaseDropdownValue.option_id
            )
            .where(
                CaseDropdownValue.case_id.in_(ids),
                CaseDropdownDefinition.workspace_id == ws,
            )
            .order_by(CaseDropdownValue.case_id, CaseDropdownValue.id),
            state,
        )
        events = await self._write(
            writer,
            t.CASE_EVENTS,
            select(
                CaseEvent.id,
                CaseEvent.case_id,
                CaseEvent.type,
                CaseEvent.data,
                CaseEvent.user_id,
                CaseEvent.change_set_id,
                CaseEvent.created_at,
                CaseEvent.updated_at,
            )
            .where(CaseEvent.workspace_id == ws, CaseEvent.case_id.in_(ids))
            .order_by(CaseEvent.case_id, CaseEvent.created_at, CaseEvent.surrogate_id),
            state,
        )
        changes = await self._write(
            writer,
            t.CASE_EVENT_CHANGES,
            select(
                CaseEventChange.id,
                CaseEventChange.case_id,
                CaseEventChange.event_id,
                CaseEventChange.change_set_id,
                CaseEventChange.field_key,
                CaseEventChange.old_value,
                CaseEventChange.new_value,
                CaseEventChange.supersedes_change_id,
                CaseEventChange.is_override,
                CaseEventChange.created_at,
            )
            .where(CaseEventChange.workspace_id == ws, CaseEventChange.case_id.in_(ids))
            .order_by(
                CaseEventChange.case_id,
                CaseEventChange.created_at,
                CaseEventChange.id,
            ),
            state,
        )
        await self._write_change_sets(writer, [*events, *changes], state)
        await self._write(
            writer,
            t.CASE_VERSIONS,
            select(
                CaseVersion.id,
                CaseVersion.case_id,
                CaseVersion.field,
                CaseVersion.version,
                CaseVersion.content,
                CaseVersion.user_id,
                CaseVersion.created_at,
                CaseVersion.updated_at,
            )
            .where(CaseVersion.workspace_id == ws, CaseVersion.case_id.in_(ids))
            .order_by(CaseVersion.case_id, CaseVersion.field, CaseVersion.version),
            state,
        )
        # Soft-deleted comments stay in the record, with their deleted_at.
        await self._write(
            writer,
            t.CASE_COMMENTS,
            select(
                CaseComment.id,
                CaseComment.case_id,
                CaseComment.content,
                CaseComment.user_id,
                CaseComment.parent_id,
                CaseComment.workflow_id,
                CaseComment.workflow_title,
                CaseComment.workflow_alias,
                CaseComment.workflow_action_name,
                CaseComment.workflow_wf_exec_id,
                CaseComment.workflow_status,
                CaseComment.last_edited_at,
                CaseComment.deleted_at,
                CaseComment.created_at,
                CaseComment.updated_at,
            )
            .where(CaseComment.workspace_id == ws, CaseComment.case_id.in_(ids))
            .order_by(
                CaseComment.case_id, CaseComment.created_at, CaseComment.surrogate_id
            ),
            state,
        )
        await self._write(
            writer,
            t.CASE_COMMENT_MENTIONS,
            select(
                CaseCommentMention.id,
                CaseCommentMention.case_id,
                CaseCommentMention.comment_id,
                CaseCommentMention.target_type,
                CaseCommentMention.target_id,
                CaseCommentMention.label,
                CaseCommentMention.created_at,
                CaseCommentMention.updated_at,
            )
            .where(
                CaseCommentMention.workspace_id == ws,
                CaseCommentMention.case_id.in_(ids),
            )
            .order_by(CaseCommentMention.case_id, CaseCommentMention.id),
            state,
        )
        await self._write(
            writer,
            t.CASE_TASKS,
            select(
                CaseTask.id,
                CaseTask.case_id,
                CaseTask.title,
                CaseTask.description,
                CaseTask.priority,
                CaseTask.status,
                CaseTask.assignee_id,
                CaseTask.workflow_id,
                CaseTask.response_action_id,
                ResponseAction.ref,
                CaseTask.default_trigger_values,
                CaseTask.position,
                CaseTask.created_at,
                CaseTask.updated_at,
            )
            .outerjoin(ResponseAction, ResponseAction.id == CaseTask.response_action_id)
            .where(CaseTask.workspace_id == ws, CaseTask.case_id.in_(ids))
            .order_by(CaseTask.case_id, CaseTask.created_at, CaseTask.surrogate_id),
            state,
        )
        await self._write(
            writer,
            t.CASE_TASK_RUNS,
            select(
                CaseTaskRun.id,
                CaseTask.case_id,
                CaseTaskRun.task_id,
                CaseTaskRun.wf_exec_id,
                CaseTaskRun.title,
                CaseTaskRun.description,
                CaseTaskRun.created_at,
                CaseTaskRun.updated_at,
            )
            .join(CaseTask, CaseTask.id == CaseTaskRun.task_id)
            .where(CaseTaskRun.workspace_id == ws, CaseTask.case_id.in_(ids))
            .order_by(
                CaseTask.case_id, CaseTaskRun.created_at, CaseTaskRun.surrogate_id
            ),
            state,
        )
        attachments = await self._write(
            writer,
            t.CASE_ATTACHMENTS,
            select(
                CaseAttachment.id,
                CaseAttachment.case_id,
                CaseAttachment.file_id,
                File.sha256,
                File.name,
                File.content_type,
                File.size,
                File.creator_id,
                File.deleted_at,
                File.created_at,
                CaseAttachment.created_at,
                CaseAttachment.updated_at,
            )
            .join(File, File.id == CaseAttachment.file_id)
            .where(CaseAttachment.case_id.in_(ids), File.workspace_id == ws)
            .order_by(CaseAttachment.case_id, CaseAttachment.id),
            state,
        )
        if params.include_attachment_bytes:
            await self._copy_attachments(writer, attachments, state)
        await self._write_linked_rows(writer, ids)
        if params.include_sessions:
            await self._write_sessions(writer, ids, state)
        return True

    async def _copy_attachments(
        self,
        writer: BundleWriter,
        attachments: Sequence[Row],
        state: ExportState,
    ) -> None:
        """Copy attachment bytes once per content hash, verifying each copy."""
        for row in attachments:
            sha256 = row["sha256"]
            if not isinstance(sha256, str) or row["file_deleted_at"] is not None:
                continue
            if writer.has_attachment(sha256):
                continue
            path = writer.attachment_path(sha256)
            try:
                await blob.download_file_to_path(
                    key=f"attachments/{sha256}",
                    bucket=self._bucket,
                    output_path=path,
                    expected_sha256=sha256,
                    redact_log_identifiers=True,
                )
            except (ClientError, blob.StorageDownloadError, ValueError):
                # The record stays in the bundle; only its bytes are absent.
                path.unlink(missing_ok=True)
                state.missing_attachments += 1
                continue
            # Checked per file: one batch of cases can hold far more than the
            # bundle limit, and the caller only sees sizes between batches.
            state.attachment_bytes += path.stat().st_size
            if (
                state.max_attachment_bytes is not None
                and state.attachment_bytes > state.max_attachment_bytes
            ):
                raise BundleError(
                    "The bundle is larger than the export limit. Narrow the"
                    " creation date range or leave out attachment contents."
                )
                continue
            writer.add_attachment(sha256)

    async def _write_change_sets(
        self, writer: BundleWriter, lines: Sequence[Row], state: ExportState
    ) -> None:
        """Write who made the changes: the agent, person or workflow behind them."""
        # One change set can span cases in different batches: write it once.
        new_ids = {
            change_set_id
            for line in lines
            if isinstance(change_set_id := line["change_set_id"], uuid.UUID)
        } - state.change_set_ids
        state.change_set_ids |= new_ids
        ids = sorted(new_ids)
        for start in range(0, len(ids), _ID_CHUNK):
            rows = await self._write(
                writer,
                t.CHANGE_SETS,
                select(
                    ChangeSet.id,
                    ChangeSet.actor_type,
                    ChangeSet.actor_id,
                    ChangeSet.on_behalf_of_user_id,
                    ChangeSet.via,
                    ChangeSet.wf_id,
                    ChangeSet.wf_exec_id,
                    ChangeSet.created_at,
                    ChangeSet.updated_at,
                )
                .where(
                    ChangeSet.workspace_id == self.workspace_id,
                    ChangeSet.id.in_(ids[start : start + _ID_CHUNK]),
                )
                .order_by(ChangeSet.id),
                state,
            )
            state.user_ids.update(
                row["actor_id"]
                for row in rows
                if row["actor_type"] == ChangeActorType.USER
                and row["actor_id"] is not None
            )

    async def _write_linked_rows(
        self, writer: BundleWriter, case_ids: list[uuid.UUID]
    ) -> None:
        """Snapshot linked table rows: a link alone points at nothing elsewhere."""
        has_links = await self.session.scalar(
            select(CaseTableRow.id)
            .where(CaseTableRow.workspace_id == self.workspace_id)
            .where(CaseTableRow.case_id.in_(case_ids))
            .limit(1)
        )
        if has_links is None:
            return
        hydrated = await CaseRowHydrator(self.session, self.role).hydrate_case_rows(
            case_ids=case_ids, include_row_data=True
        )
        writer.write(
            t.CASE_LINKED_ROWS.name,
            [
                {
                    "id": link.id,
                    "case_id": link.case_id,
                    "table_id": link.table_id,
                    "table_name": link.table_name,
                    "row_id": link.row_id,
                    "row_data": link.row_data,
                    "created_at": link.created_at,
                    "updated_at": link.updated_at,
                }
                for links in hydrated.values()
                for link in links
            ],
        )

    async def _write_sessions(
        self, writer: BundleWriter, case_ids: list[uuid.UUID], state: ExportState
    ) -> None:
        """Write case chat sessions and their history, without runtime state."""
        sessions = await self._write(
            writer,
            t.AGENT_SESSIONS,
            select(
                AgentSession.id,
                AgentSession.entity_id,
                AgentSession.title,
                AgentSession.created_by,
                AgentSession.tools,
                AgentSession.harness_type,
                AgentSession.agent_preset_id,
                AgentSession.last_error,
                AgentSession.created_at,
                AgentSession.updated_at,
            )
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.entity_type == AgentSessionEntity.CASE.value,
                AgentSession.entity_id.in_(case_ids),
            )
            .order_by(AgentSession.entity_id, AgentSession.created_at, AgentSession.id),
            state,
        )
        session_ids = [row["id"] for row in sessions]
        for start in range(0, len(session_ids), _ID_CHUNK):
            chunk = session_ids[start : start + _ID_CHUNK]
            after = 0
            while True:
                # History rows can be large, so page them by their insert order.
                result = await self.session.execute(
                    select(
                        AgentSessionHistory.surrogate_id,
                        AgentSessionHistory.id,
                        AgentSessionHistory.session_id,
                        AgentSessionHistory.content,
                        AgentSessionHistory.raw_session_line,
                        AgentSessionHistory.kind,
                        AgentSessionHistory.author_id,
                        AgentSessionHistory.origin,
                        AgentSessionHistory.created_at,
                        AgentSessionHistory.updated_at,
                    )
                    .where(
                        AgentSessionHistory.workspace_id == self.workspace_id,
                        AgentSessionHistory.session_id.in_(chunk),
                        AgentSessionHistory.surrogate_id > after,
                    )
                    .order_by(AgentSessionHistory.surrogate_id)
                    .limit(_HISTORY_BATCH_SIZE)
                )
                page = result.tuples().all()
                if not page:
                    break
                after = page[-1][0]
                names = [column.name for column in t.AGENT_SESSION_HISTORY.columns]
                rows = [dict(zip(names, row[1:], strict=True)) for row in page]
                self._collect_users(t.AGENT_SESSION_HISTORY, rows, state)
                writer.write(t.AGENT_SESSION_HISTORY.name, rows)

    async def write_definitions(self, writer: BundleWriter, state: ExportState) -> None:
        """Write the users and case type versions the exported rows refer to."""
        # fastapi-users declares these columns for the type checker only as
        # plain values, so read them from the table.
        users = User.__table__.c
        user_ids = sorted(state.user_ids)
        for start in range(0, len(user_ids), _ID_CHUNK):
            writer.write(
                t.USERS.name,
                await self._rows(
                    t.USERS,
                    select(users.id, users.email, users.first_name, users.last_name)
                    .where(users.id.in_(user_ids[start : start + _ID_CHUNK]))
                    .order_by(users.id),
                ),
            )
        fields = CaseFieldsService(self.session, self.role)
        writer.write(
            t.CASE_FIELDS.name,
            [
                {
                    "name": definition.name,
                    "display_name": definition.display_name,
                    "type": definition.type.value,
                    "kind": definition.kind.value if definition.kind else None,
                    "options": definition.options,
                }
                for definition in await fields.list_field_definitions()
                if not definition.reserved
            ],
        )
        await self._write(
            writer,
            t.CASE_DROPDOWNS,
            select(
                CaseDropdownDefinition.id,
                CaseDropdownDefinition.ref,
                CaseDropdownDefinition.name,
                CaseDropdownDefinition.is_ordered,
                CaseDropdownDefinition.icon_name,
                CaseDropdownDefinition.position,
            )
            .where(CaseDropdownDefinition.workspace_id == self.workspace_id)
            .order_by(CaseDropdownDefinition.position, CaseDropdownDefinition.ref),
            state,
        )
        await self._write(
            writer,
            t.CASE_DROPDOWN_OPTIONS,
            select(
                CaseDropdownOption.id,
                CaseDropdownDefinition.ref,
                CaseDropdownOption.ref,
                CaseDropdownOption.label,
                CaseDropdownOption.icon_name,
                CaseDropdownOption.color,
                CaseDropdownOption.position,
            )
            .join(
                CaseDropdownDefinition,
                CaseDropdownDefinition.id == CaseDropdownOption.definition_id,
            )
            .where(CaseDropdownDefinition.workspace_id == self.workspace_id)
            .order_by(CaseDropdownDefinition.ref, CaseDropdownOption.position),
            state,
        )
        actions = await self.session.execute(
            select(ResponseAction.id, ResponseAction.ref).where(
                ResponseAction.workspace_id == self.workspace_id
            )
        )
        action_refs = {str(action_id): ref for action_id, ref in actions.tuples()}
        version_ids = sorted(state.case_type_version_ids)
        for start in range(0, len(version_ids), _ID_CHUNK):
            rows = await self._rows(
                t.CASE_TYPES,
                select(
                    CaseTypeVersion.id,
                    CaseType.ref,
                    CaseType.name,
                    CaseType.description,
                    CaseType.icon,
                    CaseType.icon_color,
                    CaseTypeVersion.version,
                    CaseTypeVersion.definition,
                    CaseTypeVersion.created_at,
                    CaseTypeVersion.updated_at,
                )
                .join(CaseType, CaseType.id == CaseTypeVersion.case_type_id)
                .where(
                    CaseTypeVersion.workspace_id == self.workspace_id,
                    CaseTypeVersion.id.in_(version_ids[start : start + _ID_CHUNK]),
                )
                .order_by(CaseType.ref, CaseTypeVersion.version),
            )
            for row in rows:
                row["definition"] = _portable(row["definition"], action_refs)
            writer.write(t.CASE_TYPES.name, rows)
