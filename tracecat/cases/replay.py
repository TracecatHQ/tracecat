"""Rebuild a case as it was at a past moment from its change lines.

The inverse of ``change_lines``: start from the ``case`` snapshot line that
creating the case wrote, then set the latest line of each field up to the
moment onto it. A ``case`` line with an old value is the deletion, which holds
the case's last state. Lines that are not part of a case snapshot (comments,
tasks, attachments, sub-cases, linked rows, durations) are not applied.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from pydantic import ValidationError

from tracecat.authz.controls import require_scope
from tracecat.cases.event_schemas import CaseState, CaseStateRead
from tracecat.change_sets.service import as_of
from tracecat.db.models import Case, CaseEvent, CaseEventChange
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.service import BaseWorkspaceService

CASE_KEY = "case"
"""The field key of the creation and deletion snapshot lines."""

_FIXED_FIELDS: dict[str, str] = {
    "status": "status",
    "priority": "priority",
    "severity": "severity",
    "verdict": "verdict",
    "assignee": "assignee_id",
    "summary": "summary",
    "description": "description",
    "payload": "payload",
    "parent": "parent_id",
}
"""Fixed field line keys, and the snapshot key each sets."""

_PREFIXES = ("field:", "tag:", "dropdown:")
"""Line key prefixes of snapshot values held per ref."""


def _is_state_line() -> sa.ColumnElement[bool]:
    """Whether a line changes a value of the case snapshot (``apply_line`` uses it)."""
    field_key = CaseEventChange.field_key
    return sa.or_(
        field_key.in_(list(_FIXED_FIELDS)),
        *(field_key.startswith(prefix) for prefix in _PREFIXES),
    )


def apply_line(state: dict[str, Any], field_key: str, value: Any) -> None:
    """Set a line's new value on a case snapshot (as JSON), in place.

    The inverse of how ``change_lines`` writes each key:

    - a fixed field sets its snapshot key (``assignee`` sets ``assignee_id``,
      ``parent`` sets ``parent_id``);
    - ``field:<ref>`` sets ``fields[ref]``, or leaves it out when null, as
      snapshots leave out empty fields;
    - ``dropdown:<ref>`` sets ``dropdowns[ref]`` to the option ID;
    - ``tag:<ref>`` adds the ref to ``tags`` when true and removes it when
      false, keeping them sorted.

    Other keys are ignored.
    """
    if (name := _FIXED_FIELDS.get(field_key)) is not None:
        state[name] = value
        return
    prefix, _, ref = field_key.partition(":")
    match prefix:
        case "field":
            fields = state.setdefault("fields", {})
            if value is None:
                fields.pop(ref, None)
            else:
                fields[ref] = value
        case "dropdown":
            state.setdefault("dropdowns", {})[ref] = value
        case "tag":
            tags = {tag for tag in state.get("tags", []) if tag != ref}
            if value is True:
                tags.add(ref)
            state["tags"] = sorted(tags)
        case _:
            pass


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
                case=_case_state(case_id, deleted.old_value),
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

        state = _snapshot_dict(case_id, created.new_value)
        # The latest line of each field up to the moment, one index probe per
        # field on (case_id, field_key, created_at).
        latest = (
            await self.session.scalars(
                sa.select(CaseEventChange)
                .distinct(CaseEventChange.field_key)
                .where(
                    CaseEventChange.workspace_id == self.workspace_id,
                    CaseEventChange.case_id == case_id,
                    CaseEventChange.created_at <= at,
                    _is_state_line(),
                )
                .order_by(
                    CaseEventChange.field_key,
                    CaseEventChange.created_at.desc(),
                    CaseEventChange.id.desc(),
                )
            )
        ).all()
        lines = sorted(latest, key=lambda line: (line.created_at, line.id))
        for line in lines:
            apply_line(state, line.field_key, line.new_value)
        if state.get("case_number") is None:
            # Creation snapshots are taken before the case is numbered.
            state["case_number"] = await self._case_number(case_id, deleted)
        return CaseStateRead(
            case_id=case_id,
            as_of=at,
            deleted=False,
            case=_case_state(case_id, state),
            created_at=created.created_at,
            applied_change_ids=[created.id, *(line.id for line in lines)],
        )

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


def _snapshot_dict(case_id: uuid.UUID, value: Any) -> dict[str, Any]:
    """A snapshot line's value as a dict to apply lines to.

    Raises:
        TracecatConflictError: The snapshot was too large to store.
    """
    if not isinstance(value, dict) or value.get("truncated") is True:
        raise TracecatConflictError(
            f"Case {case_id} can't be rebuilt: its snapshot was too large to store."
        )
    return dict(value)


def _case_state(case_id: uuid.UUID, value: Any) -> CaseState:
    """Validate a rebuilt or stored snapshot as a ``CaseState``.

    Raises:
        TracecatConflictError: The snapshot was too large to store, or does
            not read as a case.
    """
    try:
        return CaseState.model_validate(_snapshot_dict(case_id, value))
    except ValidationError as e:
        raise TracecatConflictError(
            f"Case {case_id} can't be rebuilt: its recorded state is not a case."
        ) from e
