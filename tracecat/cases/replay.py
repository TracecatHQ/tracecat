"""Rebuild a case as it was at a past moment from its change lines.

Start from the ``case`` snapshot line that creating the case wrote, then
apply every later line of a snapshot field up to the moment, oldest first
(``apply_line`` in ``tracecat.cases.change_lines``, the inverse of
``change_lines``). A ``case`` line with an old value is the deletion, which
holds the case's last state. Lines that are not part of a case snapshot
(comments, tasks, attachments, sub-cases, linked rows, durations) are not
applied.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import TypeGuard

import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError

from tracecat.authz.controls import require_scope
from tracecat.cases.change_lines import (
    CASE_KEY,
    FIXED_FIELDS,
    SNAPSHOT_PREFIXES,
    apply_line,
)
from tracecat.cases.event_schemas import CaseState, CaseStateRead
from tracecat.cases.types import CaseSnapshotDict
from tracecat.change_sets.service import as_of
from tracecat.change_sets.values import TruncatedValue
from tracecat.db.models import Case, CaseEvent, CaseEventChange
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.service import BaseWorkspaceService


class CaseStateService(BaseWorkspaceService):
    """Rebuild a workspace case as it was at a past moment."""

    service_name = "case_state"

    @require_scope("case:read")
    async def state_at(
        self, case_id: uuid.UUID, at: datetime | None = None
    ) -> CaseStateRead:
        """The case as it was at ``at``, live or deleted.

        Args:
            case_id: The case.
            at: The moment; the database's clock now by default, which line
                times come from. A time without a zone is taken as UTC.

        Raises:
            TracecatNotFoundError: The case has no history, or was created
                after ``at``.
            TracecatConflictError: The case's history before ``at`` can't be
                rebuilt: it was created before change lines were recorded, or
                its snapshot was too large to store.
        """
        at = await as_of(self.session, at)
        snapshots = (
            await self.session.scalars(
                sa.select(CaseEventChange)
                .where(
                    CaseEventChange.workspace_id == self.workspace_id,
                    CaseEventChange.case_id == case_id,
                    CaseEventChange.field_key == CASE_KEY,
                )
                .order_by(CaseEventChange.created_at, CaseEventChange.id)
            )
        ).all()
        created = next((line for line in snapshots if line.new_value is not None), None)
        deleted = next((line for line in snapshots if line.old_value is not None), None)

        if deleted is not None and deleted.created_at <= at:
            return CaseStateRead(
                case_id=case_id,
                as_of=at,
                deleted=True,
                case=_case_state(case_id, _snapshot(case_id, deleted.old_value)),
                created_at=created.created_at if created is not None else None,
                deleted_at=deleted.created_at,
                applied_change_ids=[deleted.id],
            )
        if created is None:
            if snapshots or await self._has_history(case_id):
                raise TracecatConflictError(
                    f"Case {case_id} can't be rebuilt: it was created before "
                    "its changes were recorded as change lines."
                )
            raise TracecatNotFoundError(f"Case with ID {case_id} not found")
        if created.created_at > at:
            raise TracecatNotFoundError(
                f"Case {case_id} did not exist at {at.isoformat()}: it was "
                f"created at {created.created_at.isoformat()}."
            )

        state = _snapshot(case_id, created.new_value)
        applied = [created.id]
        for line, ref in await self._state_lines(case_id, created, at):
            apply_line(state, line.field_key, line.new_value, ref)
            applied.append(line.id)
        if state.get("case_number") is None:
            # Creation snapshots are taken before the case is numbered.
            state["case_number"] = await self._case_number(case_id, deleted)
        return CaseStateRead(
            case_id=case_id,
            as_of=at,
            deleted=False,
            case=_case_state(case_id, state),
            created_at=created.created_at,
            applied_change_ids=applied,
        )

    async def _state_lines(
        self, case_id: uuid.UUID, created: CaseEventChange, at: datetime
    ) -> list[tuple[CaseEventChange, str | None]]:
        """The lines that change a snapshot field, up to ``at``, oldest first.

        Leaves out the creation event's own lines, which repeat the snapshot.
        Each comes with the tag or definition ref its event recorded, for tag
        and dropdown lines; null for other lines.
        """
        field_key = CaseEventChange.field_key
        ref = sa.func.coalesce(
            CaseEvent.data["tag_ref"].astext, CaseEvent.data["definition_ref"].astext
        )
        rows = await self.session.execute(
            sa.select(CaseEventChange, ref)
            .outerjoin(
                CaseEvent,
                (CaseEvent.id == CaseEventChange.event_id)
                & (CaseEvent.workspace_id == CaseEventChange.workspace_id),
            )
            .where(
                CaseEventChange.workspace_id == self.workspace_id,
                CaseEventChange.case_id == case_id,
                # Every other line is later than the creation snapshot; the
                # creation event's own lines repeat it.
                CaseEventChange.event_id != created.event_id,
                CaseEventChange.created_at <= at,
                sa.or_(
                    field_key.in_(list(FIXED_FIELDS)),
                    *(field_key.startswith(prefix) for prefix in SNAPSHOT_PREFIXES),
                ),
            )
            .order_by(CaseEventChange.created_at, CaseEventChange.id)
        )
        return list(rows.tuples())

    async def _has_history(self, case_id: uuid.UUID) -> bool:
        """Whether the case exists or has events, if not change lines."""
        live = sa.select(Case.id).where(
            Case.workspace_id == self.workspace_id, Case.id == case_id
        )
        events = sa.select(CaseEvent.id).where(
            CaseEvent.workspace_id == self.workspace_id, CaseEvent.case_id == case_id
        )
        return bool(
            await self.session.scalar(sa.select(sa.or_(live.exists(), events.exists())))
        )

    async def _case_number(
        self, case_id: uuid.UUID, deleted: CaseEventChange | None
    ) -> int | None:
        """The case's number: from its deletion snapshot, else the live case."""
        if deleted is not None:
            number = (
                deleted.old_value.get("case_number")
                if isinstance(deleted.old_value, dict)
                else None
            )
            return number if isinstance(number, int) else None
        return await self.session.scalar(
            sa.select(Case.case_number).where(
                Case.workspace_id == self.workspace_id, Case.id == case_id
            )
        )


_SNAPSHOT_DICT_ADAPTER: TypeAdapter[CaseSnapshotDict] = TypeAdapter(CaseSnapshotDict)


def _is_truncated_value(value: Mapping[str, object]) -> TypeGuard[TruncatedValue]:
    """Return True when ``value`` is a ``cap_value`` truncation stub."""
    return (
        value.get("truncated") is True
        and isinstance(value.get("sha256"), str)
        and type(value.get("bytes")) is int
    )


def _snapshot(case_id: uuid.UUID, value: object) -> CaseSnapshotDict:
    """A copy of a snapshot line's value to apply lines to.

    A deep copy, so applying lines never writes into the loaded line's JSON.

    Raises:
        TracecatConflictError: The snapshot was too large to store or invalid.
    """
    if not isinstance(value, dict) or _is_truncated_value(value):
        raise TracecatConflictError(
            f"Case {case_id} can't be rebuilt: its snapshot was too large to store."
        )
    try:
        return _SNAPSHOT_DICT_ADAPTER.validate_python(copy.deepcopy(value))
    except ValidationError as e:
        raise TracecatConflictError(
            f"Case {case_id} can't be rebuilt: its recorded state is not a case."
        ) from e


def _case_state(case_id: uuid.UUID, snapshot: CaseSnapshotDict) -> CaseState:
    """Validate a rebuilt or stored snapshot as a ``CaseState``.

    Raises:
        TracecatConflictError: The snapshot does not read as a case.
    """
    try:
        return CaseState.model_validate(snapshot)
    except ValidationError as e:
        raise TracecatConflictError(
            f"Case {case_id} can't be rebuilt: its recorded state is not a case."
        ) from e
