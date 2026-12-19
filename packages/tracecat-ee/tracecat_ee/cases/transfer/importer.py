"""Rebuild the cases of a bundle in a workspace.

Rows are inserted with their original timestamps and never updated afterwards
through the ORM, so `updated_at` keeps the exported value. Nothing here goes
through the case services: an import records history, it does not create it,
so no case trigger, notification, or activity event is produced.

New IDs are derived from the target workspace and the source ID. Importing the
same bundle again therefore finds the cases already present and skips them.
"""

from __future__ import annotations

import tempfile
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.case_types.schemas import (
    CaseTypeCreate,
    CaseTypeDefinition,
    CaseTypeTask,
)
from tracecat.cases.enums import CaseAgentSessionInteractionOperation
from tracecat.cases.schemas import CaseFieldCreate
from tracecat.cases.service import CaseFieldsService
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    AgentSessionHistory,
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
    OrganizationMembership,
    ResponseAction,
    Table,
    TableRowChange,
    TableSchemaEvent,
    User,
    Workflow,
    WorkflowEvent,
    Workspace,
)
from tracecat.exceptions import TracecatException
from tracecat.managed_resources.guard import hold_for_customer_write
from tracecat.service import BaseWorkspaceService
from tracecat.storage import blob
from tracecat_ee.cases.transfer import tables as t
from tracecat_ee.cases.transfer.bundle import BundleReader
from tracecat_ee.cases.transfer.schemas import (
    CaseImportIssue,
    CaseImportJobCreate,
    CaseImportReport,
)
from tracecat_ee.cases.transfer.types import BundleError, Row, TableSpec

type Progress = Callable[[str, int], Awaitable[None]]

_BATCH = 500
_HISTORY_BATCH = 100
_ID_CHUNK = 1_000
_MAX_EXAMPLES = 5
_MAX_ISSUE_LINES = 200
# Updates name updated_at so the stored value is kept instead of set to now().
_CASE = sa.table(
    "case", sa.column("id"), sa.column("parent_id"), sa.column("updated_at")
)


@dataclass(slots=True)
class _Issues:
    """Collects the migration log, one line per kind of problem and subject."""

    lines: dict[tuple[str, str], CaseImportIssue] = field(default_factory=dict)

    def add(
        self, code: str, message: str, example: str | None = None, *, count: int = 1
    ) -> None:
        key = (code, message)
        if (issue := self.lines.get(key)) is None:
            if len(self.lines) >= _MAX_ISSUE_LINES:
                return
            # `code` is validated against the schema's literal here.
            issue = CaseImportIssue.model_validate(
                {"code": code, "message": message, "count": 0}
            )
            self.lines[key] = issue
        issue.count += count
        if example and example not in issue.examples:
            if len(issue.examples) < _MAX_EXAMPLES:
                issue.examples.append(example)


def _chunks[T](items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


class CaseImporter(BaseWorkspaceService):
    """Validates a bundle against a workspace and, unless dry, writes its cases."""

    service_name = "case_importer"

    def __init__(
        self,
        session: AsyncSession,
        role: Role,
        *,
        reader: BundleReader,
        job_id: uuid.UUID,
        params: CaseImportJobCreate,
        progress: Progress,
    ) -> None:
        super().__init__(session, role)
        self._reader = reader
        self._job_id = job_id
        self._params = params
        self._dry = params.dry_run
        self._progress = progress
        self._source = reader.manifest.source_workspace_id
        self._issues = _Issues()
        self._now = datetime.now(UTC)
        self._users: dict[uuid.UUID, uuid.UUID] = {}
        self._labels: dict[uuid.UUID, str] = {}
        self._bundle_cases: set[uuid.UUID] = set()
        self._history_ids: dict[str, str] = {}
        self._bundle_sessions: set[uuid.UUID] = set()
        self._skipped_cases: set[uuid.UUID] = set()
        self._skipped_sessions: set[uuid.UUID] = set()
        self._dropped: set[uuid.UUID] = set()
        # Definitions a check would create: it writes nothing, so later steps
        # read them from here.
        self._fields_planned: set[str] = set()
        self._dropdowns: dict[str, uuid.UUID] = {}
        self._dropdown_options: dict[tuple[str, str], uuid.UUID] = {}
        self._type_versions: dict[tuple[str, int], uuid.UUID] = {}

    def _new_id(self, source_id: uuid.UUID) -> uuid.UUID:
        """ID a source row gets in this workspace; stable across runs."""
        return uuid.uuid5(self.workspace_id, f"{self._source}:{source_id}")

    def _ref(self, source_id: uuid.UUID | None) -> uuid.UUID | None:
        return None if source_id is None else self._new_id(source_id)

    def _user(self, source_id: uuid.UUID | None) -> uuid.UUID | None:
        return None if source_id is None else self._users.get(source_id)

    async def _insert(
        self,
        model: type[Any],
        rows: Sequence[Row],
        *,
        skip_conflicts: bool = False,
    ) -> None:
        """Insert rows as given, so stored timestamps are the bundle's."""
        if self._dry or not rows:
            return
        statement = pg_insert(model.__table__)
        if skip_conflicts:
            statement = statement.on_conflict_do_nothing()
        await self.session.execute(statement, list(rows))

    def _owned(self, spec: TableSpec, batch_size: int = _BATCH) -> Iterator[list[Row]]:
        """Rows of a case-owned table whose case is being imported."""
        for batch in self._reader.read(spec.name, batch_size=batch_size):
            kept = [
                row
                for row in batch
                if row["case_id"] in self._bundle_cases
                and row["case_id"] not in self._skipped_cases
            ]
            if dropped := len(batch) - len(kept):
                self.logger.debug("Skipped rows", table=spec.name, rows=dropped)
            yield kept

    async def _ids_in_workspace(self, model: type[Any]) -> set[uuid.UUID]:
        result = await self.session.scalars(
            select(model.id).where(model.workspace_id == self.workspace_id)
        )
        return set(result.all())

    async def run(self) -> CaseImportReport:
        """Validate the bundle and import it unless this is a dry run.

        Raises:
            BundleError: If the import cannot run as configured. Nothing is
                kept: the caller rolls the transaction back.
        """
        manifest = self._reader.manifest
        report = CaseImportReport(
            dry_run=self._dry,
            source_workspace_id=manifest.source_workspace_id,
            source_exported_at=manifest.exported_at,
            cases_in_bundle=self._reader.row_count(t.CASES.name),
            rows={table.name: self._reader.row_count(table.name) for table in t.TABLES},
        )
        if report.cases_in_bundle > config.TRACECAT__CASE_TRANSFER_MAX_CASES:
            raise BundleError("The bundle holds more cases than one import allows")
        await self._map_users(report)
        await self._create_fields()
        await self._create_dropdowns()
        await self._create_case_types()
        await self._import_cases(report)
        if report.blocking:
            report.issues = list(self._issues.lines.values())
            if not self._dry:
                raise BundleError(
                    "Case numbers in the bundle are already used in this workspace."
                    " Run the import with renumbering, or into an empty workspace."
                )
            return report
        await self._import_field_values()
        await self._import_tags()
        await self._import_dropdowns()
        await self._import_history()
        await self._import_comments()
        await self._import_tasks()
        await self._import_attachments()
        await self._import_linked_rows()
        await self._import_sessions(report)
        report.issues = list(self._issues.lines.values())
        return report

    async def _map_users(self, report: CaseImportReport) -> None:
        """Match bundle users by email to members of this organization.

        Organization owners and admins act in a workspace without a direct
        workspace membership, so the organization is the boundary.
        """
        # fastapi-users declares these columns for the type checker only as
        # plain values, so read them from the table.
        users = User.__table__.c
        members = await self.session.execute(
            select(sa.func.lower(users.email), users.id)
            .join(OrganizationMembership, OrganizationMembership.user_id == users.id)
            .where(OrganizationMembership.organization_id == self.organization_id)
        )
        by_email = dict(members.tuples().all())
        for batch in self._reader.read(t.USERS.name):
            for row in batch:
                email = str(row["email"] or "")
                self._labels[row["id"]] = email
                if (local := by_email.get(email.lower())) is not None:
                    self._users[row["id"]] = local
                    report.users_matched += 1
                    continue
                report.users_unmatched += 1
                self._issues.add(
                    "user_unmatched",
                    "Users who are not members of this organization: what they"
                    " authored or were assigned is imported without a user.",
                    email,
                )

    async def _create_fields(self) -> None:
        """Create the custom fields of the bundle that this workspace lacks."""
        fields = CaseFieldsService(self.session, self.role)
        known = {column["name"] for column in await fields.list_fields()}
        for batch in self._reader.read(t.CASE_FIELDS.name):
            for row in batch:
                if row["name"] in known:
                    continue
                try:
                    params = CaseFieldCreate.model_validate(
                        {
                            "name": row["name"],
                            "display_name": row["display_name"],
                            "type": row["type"],
                            "kind": row["kind"],
                            "options": row["options"],
                        }
                    )
                    if self._dry:
                        self._fields_planned.add(params.name)
                    else:
                        # A savepoint keeps one bad field from failing the import.
                        async with self.session.begin_nested():
                            await self._create_field(fields, params)
                except (TracecatException, ValueError, StatementError):
                    # Its values are reported as a field that does not exist.
                    continue
                known.add(params.name)
                self._issues.add(
                    "field_created",
                    "Custom fields that do not exist in this workspace are created.",
                    params.name,
                )

    async def _create_field(
        self, fields: CaseFieldsService, params: CaseFieldCreate
    ) -> None:
        """Add a field's column and schema entry without committing."""
        await hold_for_customer_write(self.session, self.workspace_id)
        await fields._ensure_schema_ready()
        await fields.editor.create_column(params)
        # The stored schema entry is an open JSON document.
        entry: dict[str, Any] = {
            "type": params.type.value,
            "display_name": params.display_name or params.name,
        }
        if params.options:
            entry["options"] = params.options
        if params.kind is not None:
            entry["kind"] = params.kind.value
        await fields._update_field_schema(params.name, entry)

    async def _create_dropdowns(self) -> None:
        """Create the dropdowns and options of the bundle that are missing here."""
        existing = await self.session.execute(
            select(
                CaseDropdownDefinition.ref,
                CaseDropdownDefinition.id,
                CaseDropdownOption.ref,
                CaseDropdownOption.id,
            )
            .outerjoin(
                CaseDropdownOption,
                CaseDropdownOption.definition_id == CaseDropdownDefinition.id,
            )
            .where(CaseDropdownDefinition.workspace_id == self.workspace_id)
        )
        for definition_ref, definition_id, option_ref, option_id in existing.tuples():
            self._dropdowns[definition_ref] = definition_id
            if option_ref is not None:
                self._dropdown_options[(definition_ref, option_ref)] = option_id
        definitions: list[Row] = []
        for batch in self._reader.read(t.CASE_DROPDOWNS.name):
            for row in batch:
                if row["ref"] in self._dropdowns:
                    continue
                self._dropdowns[row["ref"]] = self._new_id(row["id"])
                definitions.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "ref": row["ref"],
                        "name": row["name"],
                        "is_ordered": bool(row["is_ordered"]),
                        "icon_name": row["icon_name"],
                        "position": row["position"] or 0,
                    }
                )
                self._issues.add(
                    "dropdown_created",
                    "Dropdowns and options that do not exist in this workspace"
                    " are created.",
                    row["name"],
                )
        options: list[Row] = []
        for batch in self._reader.read(t.CASE_DROPDOWN_OPTIONS.name):
            for row in batch:
                key = (row["definition_ref"], row["ref"])
                definition_id = self._dropdowns.get(row["definition_ref"])
                if definition_id is None or key in self._dropdown_options:
                    continue
                self._dropdown_options[key] = self._new_id(row["id"])
                options.append(
                    {
                        "id": self._new_id(row["id"]),
                        "definition_id": definition_id,
                        "ref": row["ref"],
                        "label": row["label"],
                        "icon_name": row["icon_name"],
                        "color": row["color"],
                        "position": row["position"] or 0,
                    }
                )
                self._issues.add(
                    "dropdown_created",
                    "Dropdowns and options that do not exist in this workspace"
                    " are created.",
                    f"{row['definition_ref']}: {row['label']}",
                )
        if self._dry or not (definitions or options):
            return
        await hold_for_customer_write(self.session, self.workspace_id)
        await self._insert(CaseDropdownDefinition, definitions)
        await self._insert(CaseDropdownOption, options)

    async def _local_definition(self, row: Row) -> CaseTypeCreate:
        """A bundle's case type version as this workspace can store it.

        Fields, tables and response actions it names that do not exist here
        are left out: an import never creates tables or anything that runs.

        Raises:
            ValueError: If what is left is not a valid case type.
        """
        definition = CaseTypeDefinition.model_validate(row["definition"] or {})
        label = f"{row['ref']} v{row['version']}"
        fields = CaseFieldsService(self.session, self.role)
        known_fields = {column["name"] for column in await fields.list_fields()}
        known_fields |= self._fields_planned
        tables = await self.session.scalars(
            select(Table.name).where(
                Table.workspace_id == self.workspace_id,
                Table.name.in_(definition.tables),
            )
        )
        known_tables = set(tables.all())
        actions = await self.session.execute(
            select(ResponseAction.ref, ResponseAction.id).where(
                ResponseAction.workspace_id == self.workspace_id
            )
        )
        action_ids = dict(actions.tuples().all())
        reduced = False

        def local(task: CaseTypeTask) -> CaseTypeTask:
            nonlocal reduced
            if task.response_action is None:
                return task
            if (action_id := action_ids.get(str(task.response_action))) is not None:
                return task.model_copy(update={"response_action": action_id})
            reduced = True
            return task.model_copy(update={"response_action": None, "args": None})

        kept_fields = [name for name in definition.fields if name in known_fields]
        kept_tables = [name for name in definition.tables if name in known_tables]
        reduced = len(kept_fields) < len(definition.fields) or len(kept_tables) < len(
            definition.tables
        )
        document = definition.model_copy(
            update={
                "fields": kept_fields,
                "tables": kept_tables,
                "task_groups": [
                    group.model_copy(
                        update={"tasks": [local(task) for task in group.tasks]}
                    )
                    for group in definition.task_groups
                ],
                "tasks": [local(task) for task in definition.tasks],
            }
        ).model_dump(mode="json")
        # Validated again: task text may name a field or table left out above.
        params = CaseTypeCreate.model_validate(
            {
                "ref": row["ref"],
                "name": row["name"],
                "description": row["description"],
                "icon": row["icon"],
                "icon_color": row["icon_color"],
                "definition": document,
            }
        )
        if reduced:
            self._issues.add(
                "case_type_reduced",
                "Case types created without the fields, tables or response"
                " actions that do not exist in this workspace.",
                label,
            )
        return params

    async def _create_case_types(self) -> None:
        """Create the case type versions of the bundle that are missing here."""
        existing = await self.session.execute(
            select(
                CaseType.ref,
                CaseType.id,
                CaseType.latest_version,
                CaseTypeVersion.version,
            )
            .outerjoin(CaseTypeVersion, CaseTypeVersion.case_type_id == CaseType.id)
            .where(CaseType.workspace_id == self.workspace_id)
        )
        types: dict[str, uuid.UUID] = {}
        latest: dict[str, int] = {}
        versions: set[tuple[str, int | None]] = set()
        for ref, type_id, latest_version, version in existing.tuples():
            types[ref] = type_id
            latest[ref] = latest_version
            versions.add((ref, version))
        new_types: dict[str, Row] = {}
        new_versions: list[Row] = []
        raised: dict[str, int] = {}
        for batch in self._reader.read(t.CASE_TYPES.name):
            for row in batch:
                ref, number = row["ref"], row["version"]
                if (ref, number) in versions:
                    continue
                try:
                    params = await self._local_definition(row)
                except ValueError:
                    # Its cases are reported and get the default type.
                    continue
                if ref not in types:
                    types[ref] = uuid.uuid5(
                        self.workspace_id, f"{self._source}:case_type:{ref}"
                    )
                    new_types[ref] = {
                        "id": types[ref],
                        "workspace_id": self.workspace_id,
                        "ref": ref,
                        "name": params.name,
                        "description": params.description,
                        "icon": params.icon,
                        "icon_color": params.icon_color,
                        "latest_version": number,
                    }
                elif ref in new_types:
                    new_types[ref]["latest_version"] = max(
                        new_types[ref]["latest_version"], number
                    )
                elif number > latest[ref]:
                    # New cases of a type are created with its latest version.
                    raised[ref] = latest[ref] = number
                versions.add((ref, number))
                self._type_versions[(ref, number)] = self._new_id(row["version_id"])
                new_versions.append(
                    {
                        "id": self._new_id(row["version_id"]),
                        "workspace_id": self.workspace_id,
                        "case_type_id": types[ref],
                        "version": number,
                        "definition": params.definition.model_dump(mode="json"),
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
                self._issues.add(
                    "case_type_created",
                    "Case type versions that do not exist in this workspace"
                    " are created.",
                    f"{ref} v{number}",
                )
        if self._dry or not new_versions:
            return
        await hold_for_customer_write(self.session, self.workspace_id)
        await self._insert(CaseType, list(new_types.values()))
        await self._insert(CaseTypeVersion, new_versions)
        for ref, number in raised.items():
            await self.session.execute(
                sa.update(CaseType)
                .where(CaseType.id == types[ref])
                .values(latest_version=number)
            )

    async def _import_cases(self, report: CaseImportReport) -> None:
        versions = await self.session.execute(
            select(CaseType.ref, CaseTypeVersion.version, CaseTypeVersion.id)
            .join(CaseType, CaseType.id == CaseTypeVersion.case_type_id)
            .where(CaseTypeVersion.workspace_id == self.workspace_id)
        )
        type_versions = {
            **self._type_versions,
            **{(ref, number): id for ref, number, id in versions.tuples()},
        }
        renumber = self._params.on_case_number_conflict == "renumber"
        if renumber and not self._dry:
            # Numbers the database allocates must not land on a number a later
            # case in the bundle keeps, so start allocating above all of them.
            highest = max(
                (
                    row["case_number"]
                    for batch in self._reader.read(t.CASES.name, batch_size=_BATCH)
                    for row in batch
                    if row["case_number"] is not None
                ),
                default=0,
            )
            workspace = Workspace.__table__.c
            await self.session.execute(
                sa.update(Workspace)
                # No row is locked when the counter is already high enough,
                # so case creation is not held up for the whole import.
                .where(
                    workspace.id == self.workspace_id,
                    workspace.last_case_number < highest,
                )
                .values(last_case_number=highest)
            )
        parents: list[dict[str, uuid.UUID]] = []
        for batch in self._reader.read(t.CASES.name):
            self._bundle_cases.update(row["id"] for row in batch)
            new_ids = [self._new_id(row["id"]) for row in batch]
            existing = set(
                (
                    await self.session.scalars(
                        select(Case.id).where(Case.id.in_(new_ids))
                    )
                ).all()
            )
            fresh = [row for row in batch if self._new_id(row["id"]) not in existing]
            for row in batch:
                if self._new_id(row["id"]) in existing:
                    self._skipped_cases.add(row["id"])
            if skipped := len(batch) - len(fresh):
                report.cases_skipped += skipped
                self._issues.add(
                    "case_exists",
                    "Cases already imported from this source were skipped.",
                    count=skipped,
                )
            numbers = [row["case_number"] for row in fresh]
            taken = set(
                (
                    await self.session.scalars(
                        select(Case.case_number).where(
                            Case.workspace_id == self.workspace_id,
                            Case.case_number.in_(numbers),
                        )
                    )
                ).all()
            )
            values: list[Row] = []
            for row in fresh:
                number: int | None = row["case_number"]
                if number in taken:
                    self._issues.add(
                        "case_number_conflict",
                        "Case numbers already used in this workspace.",
                        str(number),
                    )
                    if renumber:
                        report.cases_renumbered += 1
                        number = None
                    else:
                        report.blocking = True
                version_id = None
                if row["case_type_ref"] is not None:
                    key = (row["case_type_ref"], row["case_type_version"])
                    if (version_id := type_versions.get(key)) is None:
                        self._issues.add(
                            "case_type_unmatched",
                            "Case type versions that do not exist here: the"
                            " cases are imported with the default type.",
                            f"{key[0]} v{key[1]}",
                        )
                if row["parent_id"] is not None:
                    parents.append({"id": row["id"], "parent_id": row["parent_id"]})
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        # NULL lets the database allocate the next number.
                        "case_number": number,
                        "summary": row["summary"],
                        "description": row["description"],
                        "priority": row["priority"],
                        "severity": row["severity"],
                        "status": row["status"],
                        "verdict": row["verdict"],
                        "payload": row["payload"],
                        "assignee_id": self._user(row["assignee_id"]),
                        "parent_id": None,
                        "case_type_version_id": version_id,
                        "import_job_id": self._job_id,
                        "source_case_id": row["id"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            if not report.blocking:
                await self._insert(Case, values)
            report.cases_imported += len(values)
            await self._progress("cases", report.cases_imported)
        if report.blocking:
            report.cases_imported = 0
            return
        await self._link_parents(parents)

    async def _link_parents(self, parents: Sequence[dict[str, uuid.UUID]]) -> None:
        """Set parents once every case exists; a parent may sort after its child."""
        links: list[dict[str, uuid.UUID]] = []
        for link in parents:
            if link["id"] in self._skipped_cases:
                continue
            if link["parent_id"] not in self._bundle_cases:
                self._issues.add(
                    "parent_unresolved",
                    "Sub-cases whose parent case is not in the bundle were"
                    " imported without a parent.",
                )
                continue
            links.append(
                {
                    "case": self._new_id(link["id"]),
                    "parent": self._new_id(link["parent_id"]),
                }
            )
        if self._dry:
            return
        # Naming updated_at keeps the imported value instead of the ORM's now().
        statement = (
            sa.update(_CASE)
            .where(_CASE.c.id == sa.bindparam("case"))
            .values(parent_id=sa.bindparam("parent"), updated_at=_CASE.c.updated_at)
        )
        for chunk in _chunks(links, _BATCH):
            await self.session.execute(statement, list(chunk))

    async def _import_field_values(self) -> None:
        fields = CaseFieldsService(self.session, self.role)
        known = {column["name"] for column in await fields.list_fields()}
        known |= self._fields_planned
        for batch in self._owned(t.CASE_FIELD_VALUES):
            for row in batch:
                values: Row = {}
                for name, value in (row["values"] or {}).items():
                    if name in known:
                        values[name] = value
                        continue
                    self._issues.add(
                        "field_unmatched",
                        "Custom fields that do not exist in this workspace:"
                        " their values were not imported.",
                        name,
                    )
                # A field the check would create has no column to check against.
                values = {
                    name: value
                    for name, value in values.items()
                    if name not in self._fields_planned
                }
                # Each value is checked alone, in the check as well, so one
                # rejected value is reported and does not drop the others.
                normalized: Row = {}
                try:
                    normalized = await fields.normalize_field_values(values)
                except (TracecatException, ValueError):
                    for name, value in values.items():
                        try:
                            normalized.update(
                                await fields.normalize_field_values({name: value})
                            )
                        except (TracecatException, ValueError):
                            self._issues.add(
                                "field_value_rejected",
                                "Custom field values that this workspace's field"
                                " types do not accept were not imported.",
                                name,
                            )
                if self._dry or not normalized:
                    continue
                try:
                    # A savepoint keeps one bad row from failing the import.
                    async with self.session.begin_nested():
                        row_id = await fields.ensure_workspace_row(
                            self._new_id(row["case_id"])
                        )
                        await fields.editor.update_row(row_id=row_id, data=normalized)
                except (TracecatException, ValueError, StatementError):
                    self._issues.add(
                        "field_value_rejected",
                        "Custom field values that this workspace's field types"
                        " do not accept were not imported.",
                    )
            await self._progress("custom fields", len(batch))

    async def _import_tags(self) -> None:
        tags = await self.session.execute(
            select(CaseTag.ref, CaseTag.name, CaseTag.id).where(
                CaseTag.workspace_id == self.workspace_id
            )
        )
        by_ref: dict[str, uuid.UUID] = {}
        by_name: dict[str, uuid.UUID] = {}
        for ref, name, tag_id in tags.tuples():
            by_ref[ref] = tag_id
            by_name[name] = tag_id
        for batch in self._owned(t.CASE_TAGS):
            created: list[Row] = []
            links: list[Row] = []
            for row in batch:
                tag_id = by_ref.get(row["tag_ref"]) or by_name.get(row["tag_name"])
                if tag_id is None:
                    tag_id = self._new_id(row["tag_id"])
                    by_ref[row["tag_ref"]] = by_name[row["tag_name"]] = tag_id
                    created.append(
                        {
                            "id": tag_id,
                            "workspace_id": self.workspace_id,
                            "ref": row["tag_ref"],
                            "name": row["tag_name"],
                            "color": row["tag_color"],
                        }
                    )
                    self._issues.add(
                        "tag_created",
                        "Tags that do not exist in this workspace are created.",
                        row["tag_name"],
                    )
                links.append(
                    {"case_id": self._new_id(row["case_id"]), "tag_id": tag_id}
                )
            await self._insert(CaseTag, created)
            await self._insert(CaseTagLink, links, skip_conflicts=True)

    async def _import_dropdowns(self) -> None:
        definitions, option_ids = self._dropdowns, self._dropdown_options
        for batch in self._owned(t.CASE_DROPDOWN_VALUES):
            values: list[Row] = []
            for row in batch:
                definition_id = definitions.get(row["definition_ref"])
                option_id = option_ids.get((row["definition_ref"], row["option_ref"]))
                if definition_id is None or (
                    row["option_id"] is not None and option_id is None
                ):
                    self._issues.add(
                        "dropdown_unmatched",
                        "Dropdown values whose dropdown or option does not exist"
                        " in this workspace were not imported.",
                        f"{row['definition_name']}: {row['option_label']}",
                    )
                    continue
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "case_id": self._new_id(row["case_id"]),
                        "definition_id": definition_id,
                        "option_id": option_id,
                    }
                )
            await self._insert(CaseDropdownValue, values)

    def _actor(self, actor_type: str, source_id: uuid.UUID | None) -> uuid.UUID | None:
        """The ID a change set's actor has in this workspace, if it has one."""
        match actor_type:
            case ChangeActorType.USER:
                return self._user(source_id)
            case ChangeActorType.AGENT:
                # Only a chat that is in the bundle exists here to be opened.
                if source_id is None or source_id not in self._bundle_sessions:
                    return None
                return self._new_id(source_id)
            case _:
                # Service accounts are not carried over.
                return None

    async def _import_change_sets(self) -> None:
        workflows = await self._ids_in_workspace(Workflow)
        if self._reader.has_table(t.AGENT_SESSIONS.name):
            self._bundle_sessions = {
                row["id"]
                for batch in self._reader.read(t.AGENT_SESSIONS.name)
                for row in batch
                # Chats of cases an earlier run imported are here as well.
                if row["case_id"] in self._bundle_cases
            }
        for batch in self._reader.read(t.CHANGE_SETS.name):
            if self._dry or not batch:
                continue
            statement = pg_insert(ChangeSet)
            await self.session.execute(
                # A change set an earlier run of this bundle left behind takes
                # this run's actors: members may have joined since.
                statement.on_conflict_do_update(
                    index_elements=[ChangeSet.id],
                    set_={
                        "actor_id": statement.excluded.actor_id,
                        "on_behalf_of_user_id": statement.excluded.on_behalf_of_user_id,
                        "wf_id": statement.excluded.wf_id,
                    },
                    where=ChangeSet.workspace_id == self.workspace_id,
                ),
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "actor_type": row["actor_type"],
                        "actor_id": self._actor(row["actor_type"], row["actor_id"]),
                        "on_behalf_of_user_id": self._user(row["on_behalf_of_user_id"]),
                        "via": row["via"],
                        "wf_id": row["wf_id"] if row["wf_id"] in workflows else None,
                        "wf_exec_id": row["wf_exec_id"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in batch
                ],
            )

    def _local(self, value: object) -> object:
        """A history value with the users, cases and tasks it names by ID
        renamed to their IDs in this workspace."""
        match value:
            case str():
                return self._history_ids.get(value, value)
            case list():
                return [self._local(item) for item in value]
            case dict():
                return {key: self._local(item) for key, item in value.items()}
            case _:
                return value

    def _local_key(self, field_key: str) -> str:
        """A change line key such as ``task:<id>:status`` with its ID renamed."""
        return ":".join(
            self._history_ids.get(part, part) for part in field_key.split(":")
        )

    async def _import_history(self) -> None:
        await self._import_change_sets()
        self._history_ids = {
            **{str(source): str(local) for source, local in self._users.items()},
            **{str(source): str(self._new_id(source)) for source in self._bundle_cases},
            **{
                str(row["id"]): str(self._new_id(row["id"]))
                for batch in self._owned(t.CASE_TASKS)
                for row in batch
            },
        }
        for batch in self._owned(t.CASE_EVENTS):
            await self._insert(
                CaseEvent,
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "type": row["type"],
                        "data": self._local(row["data"]),
                        "user_id": self._user(row["user_id"]),
                        "change_set_id": self._ref(row["change_set_id"]),
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in batch
                ],
            )
            await self._progress("activity", len(batch))
        for batch in self._owned(t.CASE_EVENT_CHANGES):
            await self._insert(
                CaseEventChange,
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "event_id": self._new_id(row["event_id"]),
                        "change_set_id": self._ref(row["change_set_id"]),
                        "field_key": self._local_key(row["field_key"]),
                        "old_value": self._local(row["old_value"]),
                        "new_value": self._local(row["new_value"]),
                        "supersedes_change_id": self._ref(row["supersedes_change_id"]),
                        "is_override": row["is_override"],
                        "created_at": row["created_at"],
                    }
                    for row in batch
                ],
            )
            await self._progress("activity changes", len(batch))
        for batch in self._owned(t.CASE_VERSIONS):
            await self._insert(
                CaseVersion,
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "field": row["field"],
                        "version": row["version"],
                        "content": row["content"],
                        "user_id": self._user(row["user_id"]),
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in batch
                ],
            )
            await self._progress("versions", len(batch))

    async def _import_comments(self) -> None:
        workflows = await self._ids_in_workspace(Workflow)
        for batch in self._owned(t.CASE_COMMENTS):
            values: list[Row] = []
            for row in batch:
                workflow_id = row["workflow_id"]
                if workflow_id is not None and workflow_id not in workflows:
                    workflow_id = None
                    self._issues.add(
                        "workflow_unlinked",
                        "Comments and tasks that refer to a workflow that does"
                        " not exist here keep its name but not the link.",
                    )
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "content": row["content"],
                        "user_id": self._user(row["user_id"]),
                        "parent_id": self._ref(row["parent_id"]),
                        "workflow_id": workflow_id,
                        "workflow_title": row["workflow_title"],
                        "workflow_alias": row["workflow_alias"],
                        "workflow_action_name": row["workflow_action_name"],
                        "workflow_wf_exec_id": row["workflow_wf_exec_id"],
                        "workflow_status": row["workflow_status"],
                        "last_edited_at": row["last_edited_at"],
                        "deleted_at": row["deleted_at"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            await self._insert(CaseComment, values)
            await self._progress("comments", len(batch))
        for batch in self._owned(t.CASE_COMMENT_MENTIONS):
            mentions: list[Row] = []
            for row in batch:
                target_id = row["target_id"]
                if row["target_type"] == "user":
                    target_id = self._user(target_id)
                if target_id is None:
                    self._issues.add(
                        "mention_dropped",
                        "Mentions of users who are not members here stay in the"
                        " comment text but notify nobody.",
                    )
                    continue
                mentions.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "comment_id": self._new_id(row["comment_id"]),
                        "target_type": row["target_type"],
                        "target_id": target_id,
                        "label": row["label"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            await self._insert(CaseCommentMention, mentions, skip_conflicts=True)

    async def _import_tasks(self) -> None:
        workflows = await self._ids_in_workspace(Workflow)
        actions = await self.session.execute(
            select(ResponseAction.ref, ResponseAction.id).where(
                ResponseAction.workspace_id == self.workspace_id
            )
        )
        action_ids = dict(actions.tuples().all())
        for batch in self._owned(t.CASE_TASKS):
            values: list[Row] = []
            for row in batch:
                workflow_id = row["workflow_id"]
                if workflow_id is not None and workflow_id not in workflows:
                    workflow_id = None
                    self._issues.add(
                        "workflow_unlinked",
                        "Comments and tasks that refer to a workflow that does"
                        " not exist here keep its name but not the link.",
                    )
                action_id = action_ids.get(row["response_action_ref"])
                if row["response_action_id"] is not None and action_id is None:
                    self._issues.add(
                        "response_action_unlinked",
                        "Tasks whose response action does not exist here were"
                        " imported without it. Response actions are never"
                        " created by an import.",
                        row["response_action_ref"],
                    )
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "title": row["title"],
                        "description": row["description"],
                        "priority": row["priority"],
                        "status": row["status"],
                        "assignee_id": self._user(row["assignee_id"]),
                        "workflow_id": workflow_id,
                        "response_action_id": action_id,
                        "default_trigger_values": row["default_trigger_values"],
                        "position": row["position"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            await self._insert(CaseTask, values)
            await self._progress("tasks", len(batch))
        for batch in self._owned(t.CASE_TASK_RUNS):
            # The execution ID is unique per workspace; a run already recorded
            # here (same instance) is kept as it is.
            await self._insert(
                CaseTaskRun,
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "task_id": self._new_id(row["task_id"]),
                        "wf_exec_id": row["wf_exec_id"],
                        "title": row["title"],
                        "description": row["description"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in batch
                ],
                skip_conflicts=True,
            )

    async def _store_attachment(self, row: Row, directory: Path) -> bool:
        """Make sure the bytes of an attachment are in this instance's storage."""
        sha256: str = row["sha256"]
        bucket = config.TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS
        key = f"attachments/{sha256}"
        if not self._reader.has_attachment(sha256):
            # Storage is shared by content hash across workspaces, so a hash
            # alone proves nothing: this workspace must already hold the file.
            held = await self.session.scalar(
                select(File.id)
                .where(
                    File.workspace_id == self.workspace_id,
                    File.sha256 == sha256,
                    File.deleted_at.is_(None),
                )
                .limit(1)
            )
            if held is None:
                return False
            return await blob.file_exists(key, bucket, redact_log_identifiers=True)
        if self._dry:
            return True
        path = directory / sha256
        try:
            size = self._reader.extract_attachment(sha256, path)
            # The declared size is the bundle's claim; the bytes decide.
            if size != row["size"] or size > config.TRACECAT__MAX_ATTACHMENT_SIZE_BYTES:
                return False
            await blob.upload_file_from_path(path, key, bucket, row["content_type"])
        finally:
            path.unlink(missing_ok=True)
        return True

    async def _import_attachments(self) -> None:
        stored: dict[str, bool] = {}
        files: set[uuid.UUID] = set()
        with tempfile.TemporaryDirectory(prefix="case-import-files-") as directory:
            for batch in self._owned(t.CASE_ATTACHMENTS):
                file_rows: list[Row] = []
                links: list[Row] = []
                for row in batch:
                    if row["size"] > config.TRACECAT__MAX_ATTACHMENT_SIZE_BYTES:
                        self._issues.add(
                            "attachment_rejected",
                            "Attachments larger than this instance's size limit"
                            " were not imported.",
                            row["name"],
                        )
                        continue
                    if row["file_deleted_at"] is None:
                        sha256 = row["sha256"]
                        if sha256 not in stored:
                            stored[sha256] = await self._store_attachment(
                                row, Path(directory)
                            )
                        if not stored[sha256]:
                            self._issues.add(
                                "attachment_bytes_missing",
                                "Attachments whose contents are missing from the"
                                " bundle, or do not match their recorded size,"
                                " were not imported.",
                                row["name"],
                            )
                            continue
                    file_id = self._new_id(row["file_id"])
                    if file_id not in files:
                        files.add(file_id)
                        file_rows.append(
                            {
                                "id": file_id,
                                "workspace_id": self.workspace_id,
                                "sha256": row["sha256"],
                                "name": row["name"],
                                "content_type": row["content_type"],
                                "size": row["size"],
                                "creator_id": self._user(row["creator_id"]),
                                "deleted_at": row["file_deleted_at"],
                                "created_at": row["file_created_at"],
                                "updated_at": row["file_created_at"],
                            }
                        )
                    links.append(
                        {
                            "id": self._new_id(row["id"]),
                            "case_id": self._new_id(row["case_id"]),
                            "file_id": file_id,
                            "created_at": row["created_at"],
                            "updated_at": row["updated_at"],
                        }
                    )
                await self._insert(File, file_rows, skip_conflicts=True)
                await self._insert(CaseAttachment, links)
                await self._progress("attachments", len(batch))

    async def _import_linked_rows(self) -> None:
        tables = await self._ids_in_workspace(Table)
        for batch in self._owned(t.CASE_LINKED_ROWS):
            values: list[Row] = []
            for row in batch:
                if row["table_id"] not in tables:
                    self._issues.add(
                        "linked_row_unresolved",
                        "Linked table rows whose table does not exist in this"
                        " workspace were not linked. The bundle keeps a"
                        " snapshot of each row.",
                        row["table_name"],
                    )
                    continue
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "case_id": self._new_id(row["case_id"]),
                        "table_id": row["table_id"],
                        "row_id": row["row_id"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            await self._insert(CaseTableRow, values, skip_conflicts=True)

    async def _import_sessions(self, report: CaseImportReport) -> None:
        if not self._reader.has_table(t.AGENT_SESSIONS.name):
            return
        presets = await self._ids_in_workspace(AgentPreset)
        imported: set[uuid.UUID] = set()
        for batch in self._owned(t.AGENT_SESSIONS):
            values: list[Row] = []
            for row in batch:
                preset_id = row["agent_preset_id"]
                if preset_id is not None and preset_id not in presets:
                    preset_id = None
                    self._issues.add(
                        "agent_preset_unlinked",
                        "Chat sessions whose agent preset does not exist here"
                        " were imported without it.",
                    )
                imported.add(row["id"])
                values.append(
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "title": row["title"],
                        "created_by": self._user(row["created_by"]),
                        "entity_type": AgentSessionEntity.CASE.value,
                        "entity_id": self._new_id(row["case_id"]),
                        "tools": row["tools"],
                        "harness_type": row["harness_type"],
                        "agent_preset_id": preset_id,
                        "last_error": row["last_error"],
                        # Marks the session read-only: no further turns.
                        "imported_at": self._now,
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            await self._insert(AgentSession, values)
            # The case chat panel lists sessions through this association.
            await self._insert(
                CaseAgentSessionInteraction,
                [
                    {
                        "id": uuid.uuid5(value["id"], "case-interaction"),
                        "workspace_id": self.workspace_id,
                        "case_id": value["entity_id"],
                        "agent_session_id": value["id"],
                        "operation": CaseAgentSessionInteractionOperation.UPDATE.value,
                        "created_at": value["created_at"],
                        "updated_at": value["updated_at"],
                    }
                    for value in values
                ],
            )
            report.sessions_imported += len(values)
        by_session: defaultdict[uuid.UUID, int] = defaultdict(int)
        for batch in self._reader.read(
            t.AGENT_SESSION_HISTORY.name, batch_size=_HISTORY_BATCH
        ):
            rows = [row for row in batch if row["session_id"] in imported]
            for row in rows:
                by_session[row["session_id"]] += 1
            await self._insert(
                AgentSessionHistory,
                [
                    {
                        "id": self._new_id(row["id"]),
                        "workspace_id": self.workspace_id,
                        "session_id": self._new_id(row["session_id"]),
                        "content": row["content"],
                        "raw_session_line": row["raw_session_line"],
                        "kind": row["kind"],
                        "author_id": self._user(row["author_id"]),
                        "origin": row["origin"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in rows
                ],
            )
            await self._progress("chat history", len(rows))


async def undo_import(
    session: AsyncSession, workspace_id: uuid.UUID, job_id: uuid.UUID
) -> int:
    """Delete one batch of the cases an import created, with what they own.

    Returns:
        Cases deleted; zero when none are left.
    """
    case_ids = (
        await session.scalars(
            select(Case.id)
            .where(Case.workspace_id == workspace_id, Case.import_job_id == job_id)
            .limit(_BATCH)
        )
    ).all()
    if not case_ids:
        return 0
    file_ids = (
        await session.scalars(
            select(CaseAttachment.file_id).where(CaseAttachment.case_id.in_(case_ids))
        )
    ).all()
    # Sessions and activity are not tied to the case by a foreign key.
    await session.execute(
        sa.delete(AgentSession).where(
            AgentSession.workspace_id == workspace_id,
            AgentSession.entity_type == AgentSessionEntity.CASE.value,
            AgentSession.entity_id.in_(case_ids),
            AgentSession.imported_at.is_not(None),
        )
    )
    change_set_ids: set[uuid.UUID] = set()
    for model in (CaseEventChange, CaseEvent):
        deleted = await session.scalars(
            sa.delete(model)
            .where(model.workspace_id == workspace_id, model.case_id.in_(case_ids))
            .returning(model.change_set_id)
        )
        change_set_ids.update(item for item in deleted.all() if item is not None)
    users = (
        CaseEvent,
        CaseEventChange,
        WorkflowEvent,
        TableRowChange,
        TableSchemaEvent,
    )
    for chunk in _chunks(list(change_set_ids), _ID_CHUNK):
        # Change sets go with the activity, unless other history still uses one.
        await session.execute(
            sa.delete(ChangeSet).where(
                ChangeSet.workspace_id == workspace_id,
                ChangeSet.id.in_(chunk),
                *(
                    ~sa.exists().where(model.change_set_id == ChangeSet.id)
                    for model in users
                ),
            )
        )
    # Children before parents, so a parent's delete never orphans a kept case.
    await session.execute(
        sa.update(_CASE)
        .where(_CASE.c.parent_id.in_(case_ids))
        .values(parent_id=None, updated_at=_CASE.c.updated_at)
    )
    await session.execute(sa.delete(Case).where(Case.id.in_(case_ids)))
    if file_ids:
        # Stored bytes are shared by content hash, so only the records go.
        # A file another case still links to is kept.
        await session.execute(
            sa.delete(File).where(
                File.workspace_id == workspace_id,
                File.id.in_(file_ids),
                ~select(CaseAttachment.id)
                .where(CaseAttachment.file_id == File.id)
                .exists(),
            )
        )
    return len(case_ids)
