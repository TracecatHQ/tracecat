from __future__ import annotations

import uuid
from collections.abc import Sequence

from slugify import slugify
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from tracecat.authz.controls import require_scope
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownDefinitionCreate,
    CaseDropdownDefinitionUpdate,
    CaseDropdownOptionCreate,
    CaseDropdownOptionUpdate,
    CaseDropdownValueInput,
    CaseDropdownValueRead,
    CaseDropdownValueSet,
)
from tracecat.cases.event_schemas import DropdownValueChangedEvent
from tracecat.cases.events import CaseEventsService
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    Case,
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDropdownValue,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.managed_resources.guard import ensure_unmanaged, hold_for_customer_write
from tracecat.service import BaseWorkspaceService, requires_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.enums import SyncResourceType


class CaseDropdownDefinitionsService(BaseWorkspaceService):
    """Service for managing workspace-scoped dropdown definitions and their options."""

    service_name = "case_dropdown_definitions"

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_definitions(self) -> Sequence[CaseDropdownDefinition]:
        """List all dropdown definitions for the workspace, ordered by position."""
        stmt = (
            select(CaseDropdownDefinition)
            .where(CaseDropdownDefinition.workspace_id == self.workspace_id)
            .options(selectinload(CaseDropdownDefinition.options))
            # Deterministic insertion-order tiebreaker: position defaults to 0,
            # and offset pagination over an unstable order can duplicate or
            # drop items. created_at is unsuitable because now() is pinned
            # within a transaction.
            .order_by(
                CaseDropdownDefinition.position,
                CaseDropdownDefinition.surrogate_id,
            )
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    # Any case scope may fetch a definition: mutation flows (REST handlers and
    # MCP tools) look up the definition first, so requiring case:read alone
    # would block write-only roles.
    @require_scope(
        "case:read", "case:create", "case:update", "case:delete", require_all=False
    )
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_definition(self, definition_id: uuid.UUID) -> CaseDropdownDefinition:
        """Get a single dropdown definition by ID."""
        stmt = (
            select(CaseDropdownDefinition)
            .where(
                CaseDropdownDefinition.workspace_id == self.workspace_id,
                CaseDropdownDefinition.id == definition_id,
            )
            .options(selectinload(CaseDropdownDefinition.options))
        )
        result = await self.session.execute(stmt)
        definition = result.scalar_one_or_none()
        if definition is None:
            raise TracecatNotFoundError(
                f"Dropdown definition {definition_id} not found"
            )
        return definition

    @require_scope(
        "case:read", "case:create", "case:update", "case:delete", require_all=False
    )
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_definition_by_ref(self, ref: str) -> CaseDropdownDefinition:
        """Get a single dropdown definition by its slug ref."""
        stmt = (
            select(CaseDropdownDefinition)
            .where(
                CaseDropdownDefinition.workspace_id == self.workspace_id,
                CaseDropdownDefinition.ref == ref,
            )
            .options(selectinload(CaseDropdownDefinition.options))
        )
        result = await self.session.execute(stmt)
        definition = result.scalar_one_or_none()
        if definition is None:
            raise TracecatNotFoundError(
                f"Dropdown definition with ref '{ref}' not found"
            )
        return definition

    @require_scope("case:create")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def create_definition(
        self, params: CaseDropdownDefinitionCreate
    ) -> CaseDropdownDefinition:
        """Create a dropdown definition with initial options."""
        await hold_for_customer_write(self.session, self.workspace_id)
        definition = CaseDropdownDefinition(
            workspace_id=self.workspace_id,
            name=params.name,
            ref=params.ref,
            is_ordered=params.is_ordered,
            required_on_closure=params.required_on_closure,
            icon_name=params.icon_name,
            position=params.position,
        )
        self.session.add(definition)
        try:
            await self.session.flush()
            for opt in params.options:
                option = CaseDropdownOption(
                    definition_id=definition.id,
                    label=opt.label,
                    ref=opt.ref,
                    icon_name=opt.icon_name,
                    color=opt.color,
                    position=opt.position,
                )
                self.session.add(option)
            await self.session.commit()
        except IntegrityError as err:
            await self.session.rollback()
            if not is_unique_violation(
                err,
                "uq_case_dropdown_definition_ref_workspace",
                "uq_case_dropdown_option_ref_definition",
            ):
                raise
            raise TracecatValidationError(
                "Dropdown definition with this ref already exists"
            ) from err
        await self.session.refresh(definition)
        return definition

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def update_definition(
        self,
        definition: CaseDropdownDefinition,
        params: CaseDropdownDefinitionUpdate,
        *,
        commit: bool = True,
    ) -> CaseDropdownDefinition:
        """Update an existing dropdown definition.

        Pass ``commit=False`` to leave the change in the caller's transaction.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition.id,
        )
        update_data = params.model_dump(exclude_unset=True)

        # Keep name/ref aligned when only the name is edited.
        if "name" in update_data:
            if not update_data["name"]:
                raise TracecatValidationError("Dropdown name cannot be empty")
            if "ref" not in update_data:
                generated_ref = slugify(update_data["name"], separator="_")
                if not generated_ref:
                    raise TracecatValidationError(
                        "Dropdown name must produce a valid reference"
                    )
                update_data["ref"] = generated_ref

        # Reject explicitly empty refs.
        if "ref" in update_data:
            ref = update_data["ref"]
            if ref is None:
                raise TracecatValidationError("Dropdown reference cannot be empty")
            stripped_ref = ref.strip()
            if not stripped_ref:
                raise TracecatValidationError("Dropdown reference cannot be empty")
            update_data["ref"] = stripped_ref

        for key, value in update_data.items():
            setattr(definition, key, value)
        try:
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
        except IntegrityError as err:
            await self.session.rollback()
            if not is_unique_violation(
                err, "uq_case_dropdown_definition_ref_workspace"
            ):
                raise
            raise TracecatValidationError(
                "Dropdown definition with this ref already exists"
            ) from err
        await self.session.refresh(definition)
        return definition

    @require_scope("case:delete")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def delete_definition(self, definition: CaseDropdownDefinition) -> None:
        """Delete a dropdown definition and all associated options/values.

        Each case with a selection gets a dropdown value changed event that
        clears it, in the same transaction.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition.id,
        )
        if not await self._record_values_cleared(definition.id):
            return
        await self.session.delete(definition)
        await self.session.commit()

    async def _record_values_cleared(
        self, definition_id: uuid.UUID, option_id: uuid.UUID | None = None
    ) -> bool:
        """Record clearing the selections a definition (or one option) delete removes.

        Locks the definition, then every selection of it, before reading them.
        A first selection waits for this delete (its insert checks the
        definition), and a change to an existing selection finishes first and
        is read as it ends up, so each cleared value is the one removed.
        Selections are filtered after locking, so one that changes while this
        waits is still read.

        Args:
            definition_id: The dropdown whose values are going.
            option_id: Only the cases with this option selected, when one
                option is deleted.

        Returns:
            False when the definition is already gone (a concurrent delete),
            so there is nothing left to record or delete.
        """
        definition = (
            await self.session.execute(
                select(CaseDropdownDefinition.ref, CaseDropdownDefinition.name)
                .where(
                    CaseDropdownDefinition.id == definition_id,
                    CaseDropdownDefinition.workspace_id == self.workspace_id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if definition is None:
            return False
        # Locks only the selections: a join to the options would drop a
        # selection whose option changed while this waited for its lock.
        selections = await self.session.execute(
            select(CaseDropdownValue.case_id, CaseDropdownValue.option_id)
            .join(Case, Case.id == CaseDropdownValue.case_id)
            .where(
                CaseDropdownValue.definition_id == definition_id,
                Case.workspace_id == self.workspace_id,
            )
            .order_by(CaseDropdownValue.case_id)
            .with_for_update(of=CaseDropdownValue)
        )
        cleared = [
            (case_id, old_option_id)
            for case_id, old_option_id in selections.tuples()
            if old_option_id is not None
            and (option_id is None or old_option_id == option_id)
        ]
        labels: dict[uuid.UUID, str] = {}
        if cleared:
            # Share-locked, so a concurrent rename either lands first and is
            # recorded, or waits until this delete commits.
            rows = await self.session.execute(
                select(CaseDropdownOption.id, CaseDropdownOption.label)
                .where(CaseDropdownOption.id.in_({old for _, old in cleared}))
                .order_by(CaseDropdownOption.id)
                .with_for_update(read=True)
            )
            labels = dict(rows.tuples().all())
        await CaseEventsService(
            session=self.session, role=self.role
        ).record_removed_values(
            [
                (
                    case_id,
                    DropdownValueChangedEvent(
                        definition_id=str(definition_id),
                        definition_ref=definition.ref,
                        definition_name=definition.name,
                        old_option_id=str(old_option_id),
                        old_option_label=labels.get(old_option_id),
                    ),
                )
                for case_id, old_option_id in cleared
            ]
        )
        return True

    # --- Option CRUD ---

    async def _get_option(
        self, definition_id: uuid.UUID, option_id: uuid.UUID
    ) -> CaseDropdownOption:
        """Get an option by ID, scoped to the definition and current workspace."""
        stmt = (
            select(CaseDropdownOption)
            .join(
                CaseDropdownDefinition,
                CaseDropdownOption.definition_id == CaseDropdownDefinition.id,
            )
            .where(
                CaseDropdownOption.id == option_id,
                CaseDropdownOption.definition_id == definition_id,
                CaseDropdownDefinition.workspace_id == self.workspace_id,
            )
        )
        result = await self.session.execute(stmt)
        option = result.scalar_one_or_none()
        if option is None:
            raise TracecatNotFoundError(
                f"Dropdown option {option_id} not found for definition {definition_id}"
            )
        return option

    @require_scope("case:create")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def add_option(
        self,
        definition_id: uuid.UUID,
        params: CaseDropdownOptionCreate,
    ) -> CaseDropdownOption:
        """Add an option to a dropdown definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition_id,
        )
        option = CaseDropdownOption(
            definition_id=definition_id,
            label=params.label,
            ref=params.ref,
            icon_name=params.icon_name,
            color=params.color,
            position=params.position,
        )
        self.session.add(option)
        try:
            await self.session.commit()
        except IntegrityError as err:
            await self.session.rollback()
            if not is_unique_violation(err, "uq_case_dropdown_option_ref_definition"):
                raise
            raise TracecatValidationError(
                "Option with this ref already exists for this dropdown"
            ) from err
        await self.session.refresh(option)
        return option

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def update_option(
        self,
        definition_id: uuid.UUID,
        option_id: uuid.UUID,
        params: CaseDropdownOptionUpdate,
    ) -> CaseDropdownOption:
        """Update a dropdown option belonging to the given definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition_id,
        )
        option = await self._get_option(definition_id, option_id)
        for key, value in params.model_dump(exclude_unset=True).items():
            setattr(option, key, value)
        try:
            await self.session.commit()
        except IntegrityError as err:
            await self.session.rollback()
            if not is_unique_violation(err, "uq_case_dropdown_option_ref_definition"):
                raise
            raise TracecatValidationError(
                "Option with this ref already exists for this dropdown"
            ) from err
        await self.session.refresh(option)
        return option

    @require_scope("case:delete")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def delete_option(
        self, definition_id: uuid.UUID, option_id: uuid.UUID
    ) -> None:
        """Delete a dropdown option belonging to the given definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition_id,
        )
        option = await self._get_option(definition_id, option_id)
        if not await self._record_values_cleared(definition_id, option.id):
            return
        await self.session.delete(option)
        await self.session.commit()

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def reorder_options(
        self, definition_id: uuid.UUID, option_ids: list[uuid.UUID]
    ) -> None:
        """Reorder options by setting positions according to the given ID list."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
            local_id=definition_id,
        )
        for position, oid in enumerate(option_ids):
            stmt = select(CaseDropdownOption).where(
                CaseDropdownOption.definition_id == definition_id,
                CaseDropdownOption.id == oid,
            )
            result = await self.session.execute(stmt)
            option = result.scalar_one_or_none()
            if option is not None:
                option.position = position
        await self.session.commit()


class CaseDropdownValuesService(BaseWorkspaceService):
    """Service for reading/writing per-case dropdown values."""

    service_name = "case_dropdown_values"

    async def _get_case(self, case_id: uuid.UUID) -> Case:
        stmt = select(Case).where(
            Case.workspace_id == self.workspace_id,
            Case.id == case_id,
        )
        result = await self.session.execute(stmt)
        case = result.scalar_one_or_none()
        if case is None:
            raise TracecatNotFoundError(f"Case {case_id} not found")
        return case

    async def _resolve_definition_id(
        self,
        *,
        definition_id: uuid.UUID | None,
        definition_ref: str | None,
    ) -> uuid.UUID:
        if definition_id is not None:
            stmt = select(CaseDropdownDefinition.id).where(
                CaseDropdownDefinition.workspace_id == self.workspace_id,
                CaseDropdownDefinition.id == definition_id,
            )
            resolved_definition_id = await self.session.scalar(stmt)
            if resolved_definition_id is None:
                raise TracecatNotFoundError(
                    f"Dropdown definition {definition_id} not found"
                )
            return resolved_definition_id

        if definition_ref is None:
            raise TracecatValidationError(
                "Either definition_id or definition_ref must be provided"
            )

        stmt = select(CaseDropdownDefinition.id).where(
            CaseDropdownDefinition.workspace_id == self.workspace_id,
            CaseDropdownDefinition.ref == definition_ref,
        )
        resolved_definition_id = await self.session.scalar(stmt)
        if resolved_definition_id is None:
            raise TracecatNotFoundError(
                f"Dropdown definition with ref '{definition_ref}' not found"
            )
        return resolved_definition_id

    async def _resolve_option_id(
        self,
        *,
        definition_id: uuid.UUID,
        option_id: uuid.UUID | None,
        option_ref: str | None,
    ) -> uuid.UUID | None:
        if option_id is not None:
            stmt = select(CaseDropdownOption.id).where(
                CaseDropdownOption.id == option_id,
                CaseDropdownOption.definition_id == definition_id,
            )
            resolved_option_id = await self.session.scalar(stmt)
            if resolved_option_id is None:
                raise TracecatNotFoundError(
                    f"Dropdown option {option_id} not found for definition {definition_id}"
                )
            return resolved_option_id

        if option_ref is None:
            return None

        stmt = select(CaseDropdownOption.id).where(
            CaseDropdownOption.ref == option_ref,
            CaseDropdownOption.definition_id == definition_id,
        )
        resolved_option_id = await self.session.scalar(stmt)
        if resolved_option_id is None:
            raise TracecatNotFoundError(
                f"Dropdown option with ref '{option_ref}' not found for definition {definition_id}"
            )
        return resolved_option_id

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_values_for_case(
        self, case_id: uuid.UUID
    ) -> list[CaseDropdownValueRead]:
        """List all dropdown values for a case with definition/option info."""
        # Validate case belongs to this workspace
        await self._get_case(case_id)
        stmt = (
            select(CaseDropdownValue)
            .where(CaseDropdownValue.case_id == case_id)
            .options(
                selectinload(CaseDropdownValue.definition).selectinload(
                    CaseDropdownDefinition.options
                ),
                selectinload(CaseDropdownValue.option),
            )
        )
        result = await self.session.execute(stmt)
        rows = result.scalars().all()

        return [
            CaseDropdownValueRead(
                id=row.id,
                definition_id=row.definition_id,
                definition_ref=row.definition.ref,
                definition_name=row.definition.name,
                option_id=row.option.id if row.option else None,
                option_label=row.option.label if row.option else None,
                option_ref=row.option.ref if row.option else None,
                option_icon_name=row.option.icon_name if row.option else None,
                option_color=row.option.color if row.option else None,
            )
            for row in rows
        ]

    async def _set_value(
        self,
        *,
        case: Case,
        definition_id: uuid.UUID,
        params: CaseDropdownValueSet,
        record_agent_interaction: bool = True,
    ) -> CaseDropdownValueRead:
        case_id = case.id
        # Resolve definition info (workspace-scoped)
        def_stmt = select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.id == definition_id,
            CaseDropdownDefinition.workspace_id == self.workspace_id,
        )
        def_result = await self.session.execute(def_stmt)
        definition = def_result.scalar_one_or_none()
        if definition is None:
            raise TracecatNotFoundError(
                f"Dropdown definition {definition_id} not found"
            )

        # Resolve new option label and validate it belongs to the definition
        new_option_label: str | None = None
        new_option: CaseDropdownOption | None = None
        if params.option_id is not None:
            opt_stmt = select(CaseDropdownOption).where(
                CaseDropdownOption.id == params.option_id,
                CaseDropdownOption.definition_id == definition_id,
            )
            opt_result = await self.session.execute(opt_stmt)
            new_option = opt_result.scalar_one_or_none()
            if new_option is None:
                raise TracecatNotFoundError(
                    f"Dropdown option {params.option_id} not found for definition {definition_id}"
                )
            new_option_label = new_option.label

        # NO KEY UPDATE serializes dropdown writes without blocking FK inserts.
        await self.session.execute(
            select(Case.id).where(Case.id == case_id).with_for_update(key_share=True)
        )
        # Concurrent first writes converge on one row.
        await self.session.execute(
            pg_insert(CaseDropdownValue)
            .values(case_id=case_id, definition_id=definition_id, option_id=None)
            .on_conflict_do_nothing(constraint="uq_case_dropdown_value_case_definition")
        )
        row = (
            await self.session.scalars(
                select(CaseDropdownValue)
                .where(
                    CaseDropdownValue.case_id == case_id,
                    CaseDropdownValue.definition_id == definition_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()

        old_option_id = row.option.id if row.option else None
        old_option_label = row.option.label if row.option else None
        result = CaseDropdownValueRead(
            id=row.id,
            definition_id=definition_id,
            definition_ref=definition.ref,
            definition_name=definition.name,
            option_id=params.option_id,
            option_label=new_option_label,
            option_ref=new_option.ref if new_option else None,
            option_icon_name=new_option.icon_name if new_option else None,
            option_color=new_option.color if new_option else None,
        )
        if old_option_id == params.option_id:
            # Already set: nothing changed, so there is no event.
            return result
        row.option_id = params.option_id
        await self.session.flush()

        event = DropdownValueChangedEvent(
            definition_id=str(definition_id),
            definition_ref=definition.ref,
            definition_name=definition.name,
            old_option_id=str(old_option_id) if old_option_id else None,
            old_option_label=old_option_label,
            new_option_id=str(params.option_id) if params.option_id else None,
            new_option_label=new_option_label,
        )
        events_service = CaseEventsService(session=self.session, role=self.role)
        await events_service.create_event(
            case=case,
            event=event,
            record_agent_interaction=record_agent_interaction,
        )
        return result

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def set_value(
        self,
        case_id: uuid.UUID,
        definition_id: uuid.UUID,
        params: CaseDropdownValueSet,
        *,
        commit: bool = True,
    ) -> CaseDropdownValueRead:
        """Set (upsert) or clear a dropdown value for a case. Records an event."""
        case = await self._get_case(case_id)
        result = await self._set_value(
            case=case,
            definition_id=definition_id,
            params=params,
        )
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return result

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def set_value_from_input(
        self,
        case_id: uuid.UUID,
        value: CaseDropdownValueInput,
        *,
        commit: bool = True,
    ) -> CaseDropdownValueRead:
        """Resolve identifiers and set or clear a single dropdown value on a case."""
        case = await self._get_case(case_id)
        definition_id = await self._resolve_definition_id(
            definition_id=value.definition_id,
            definition_ref=value.definition_ref,
        )
        option_id = await self._resolve_option_id(
            definition_id=definition_id,
            option_id=value.option_id,
            option_ref=value.option_ref,
        )
        result = await self._set_value(
            case=case,
            definition_id=definition_id,
            params=CaseDropdownValueSet(option_id=option_id),
        )
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return result

    # Note: dual create/update scope because this serves both the case-create
    # and case-update paths, whose CasesService callers enforce the specific
    # scope. Direct value updates must use set_value or set_value_from_input.
    @require_scope("case:create", "case:update", require_all=False)
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def apply_values(
        self,
        case: Case | uuid.UUID,
        values: Sequence[CaseDropdownValueInput],
        *,
        commit: bool = True,
        record_agent_interaction: bool = True,
    ) -> list[CaseDropdownValueRead]:
        """Apply multiple dropdown selections to a case in a single transaction."""
        if isinstance(case, uuid.UUID):
            case = await self._get_case(case)
        elif case.workspace_id != self.workspace_id:
            # Preserve the same tenant scoping _get_case enforces for UUIDs.
            raise TracecatNotFoundError(f"Case {case.id} not found")
        seen_definition_ids: set[uuid.UUID] = set()
        results: list[CaseDropdownValueRead] = []

        for value in values:
            definition_id = await self._resolve_definition_id(
                definition_id=value.definition_id,
                definition_ref=value.definition_ref,
            )
            if definition_id in seen_definition_ids:
                raise TracecatValidationError(
                    f"Duplicate dropdown definition {definition_id} in request"
                )
            seen_definition_ids.add(definition_id)

            option_id = await self._resolve_option_id(
                definition_id=definition_id,
                option_id=value.option_id,
                option_ref=value.option_ref,
            )

            result = await self._set_value(
                case=case,
                definition_id=definition_id,
                params=CaseDropdownValueSet(option_id=option_id),
                record_agent_interaction=record_agent_interaction,
            )
            results.append(result)

        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return results
