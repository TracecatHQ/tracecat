from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound, NoResultFound

from tracecat.audit.logger import AuditEventDetails, audit_log, emit_audit_event
from tracecat.authz.controls import require_scope
from tracecat.contexts import ctx_role, ctx_run
from tracecat.db.models import WorkspaceVariable
from tracecat.exceptions import TracecatAuthorizationError, TracecatNotFoundError
from tracecat.identifiers import VariableID
from tracecat.managed_resources.guard import (
    ensure_unmanaged,
    hold_for_customer_write,
    refresh_for_customer_write,
)
from tracecat.managed_resources.values import (
    changed_fields,
    ensure_values_only_update,
)
from tracecat.service import BaseWorkspaceService
from tracecat.variables.schemas import (
    VariableCreate,
    VariableSearch,
    VariableUpdate,
)
from tracecat.workspace_sync.enums import SyncResourceType


class VariablesService(BaseWorkspaceService):
    """Workspace variables service."""

    service_name = "variables"

    async def list_variables(
        self, *, environment: str | None = None
    ) -> Sequence[WorkspaceVariable]:
        statement = select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == self.workspace_id
        )
        if environment is not None:
            statement = statement.where(WorkspaceVariable.environment == environment)
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def search_variables(
        self, params: VariableSearch
    ) -> Sequence[WorkspaceVariable]:
        statement = select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == self.workspace_id
        )

        if params.environment is not None:
            statement = statement.where(
                WorkspaceVariable.environment == params.environment
            )
        if params.names:
            statement = statement.where(WorkspaceVariable.name.in_(params.names))
        if params.ids:
            statement = statement.where(WorkspaceVariable.id.in_(params.ids))

        result = await self.session.execute(statement)
        return result.scalars().all()

    @require_scope("variable:read")
    async def get_variable_value(
        self,
        name: str,
        key: str,
        *,
        environment: str | None = None,
    ) -> Any | None:
        """Return the value for a specific key in a workspace variable, if present."""
        variables = await self.search_variables(
            VariableSearch(names={name}, environment=environment)
        )
        for variable in variables:
            if (value := variable.values.get(key)) is not None:
                return value
        return None

    @classmethod
    async def get_current_value(cls, name: str, key: str) -> Any | None:
        """Lookup a variable value using the current role and run environment."""
        role = ctx_role.get()
        run_ctx = ctx_run.get()
        environment = run_ctx.environment if run_ctx else None
        try:
            async with cls.with_session(role=role) as service:
                return await service.get_variable_value(
                    name, key, environment=environment
                )
        except TracecatAuthorizationError:
            return None

    async def get_variable(self, variable_id: VariableID) -> WorkspaceVariable:
        statement = select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == self.workspace_id,
            WorkspaceVariable.id == variable_id,
        )
        result = await self.session.execute(statement)
        try:
            return result.scalar_one()
        except MultipleResultsFound as exc:
            self.logger.error(
                "Multiple variables found with ID",
                variable_id=variable_id,
                workspace=self.workspace_id,
            )
            raise TracecatNotFoundError(
                "Multiple variables found when searching by ID"
            ) from exc
        except NoResultFound as exc:
            self.logger.warning(
                "Variable not found",
                variable_id=variable_id,
                workspace=self.workspace_id,
            )
            raise TracecatNotFoundError(
                "Variable not found when searching by ID. Please check that the ID was correctly input."
            ) from exc

    async def get_variable_by_name(
        self, name: str, *, environment: str | None = None
    ) -> WorkspaceVariable:
        statement = select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == self.workspace_id,
            WorkspaceVariable.name == name,
        )
        if environment is not None:
            statement = statement.where(WorkspaceVariable.environment == environment)
        result = await self.session.execute(statement)
        try:
            return result.scalar_one()
        except MultipleResultsFound as exc:
            self.logger.error(
                "Multiple variables found with name",
                variable_name=name,
                workspace=self.workspace_id,
                environment=environment,
            )
            raise TracecatNotFoundError(
                "Multiple variables found when searching by name."
                f" Expected one variable {name!r} (env: {environment!r}) only."
            ) from exc
        except NoResultFound as exc:
            self.logger.warning(
                "Variable not found",
                variable_name=name,
                workspace=self.workspace_id,
                environment=environment,
            )
            raise TracecatNotFoundError(
                f"Variable {name!r} (env: {environment!r}) not found when searching by name."
                " Please double check that the name was correctly input."
            ) from exc

    @require_scope("variable:read")
    async def read_variable_by_name(
        self, name: str, *, environment: str | None = None
    ) -> WorkspaceVariable:
        """Get a variable by name for an actor and audit the read.

        Internal reads, such as the executor route, use ``get_variable_by_name``.
        """
        variable = await self.get_variable_by_name(name, environment=environment)
        await emit_audit_event(
            resource_type="workspace_variable",
            action="read",
            resource_id=variable.id,
            data={
                "variable_name": variable.name,
                "key_names": sorted(variable.values or {}),
            },
            role=self.role,
            session=self.session,
        )
        return variable

    # === Audit metadata ===

    def _variable_create_audit_details(
        self, params: VariableCreate
    ) -> AuditEventDetails:
        return AuditEventDetails(
            data={"variable_name": params.name, "key_names": sorted(params.values)}
        )

    def _variable_update_audit_details(
        self, variable: WorkspaceVariable, params: VariableUpdate
    ) -> AuditEventDetails:
        values = params.values if params.values is not None else variable.values
        return AuditEventDetails(
            data={
                "variable_name": variable.name,
                "key_names": sorted(values or {}),
                "changed_fields": sorted(params.model_fields_set),
            }
        )

    def _variable_delete_audit_details(
        self, variable: WorkspaceVariable
    ) -> AuditEventDetails:
        return AuditEventDetails(
            data={
                "variable_name": variable.name,
                "key_names": sorted(variable.values or {}),
            }
        )

    @require_scope("variable:create")
    @audit_log(
        resource_type="workspace_variable",
        action="create",
        attempt_metadata=_variable_create_audit_details,
    )
    async def create_variable(self, params: VariableCreate) -> WorkspaceVariable:
        await hold_for_customer_write(self.session, self.workspace_id)
        variable = WorkspaceVariable(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            values=dict(params.values),
            environment=params.environment,
            tags=params.tags,
        )
        self.session.add(variable)
        await self.session.commit()
        await self.session.refresh(variable)
        return variable

    @require_scope("variable:update")
    @audit_log(
        resource_type="workspace_variable",
        action="update",
        attempt_metadata=_variable_update_audit_details,
    )
    async def update_variable(
        self, variable: WorkspaceVariable, params: VariableUpdate
    ) -> WorkspaceVariable:
        # Compare against the variable as it is once no content pack
        # upgrade can be changing it, not as the caller loaded it.
        await refresh_for_customer_write(self.session, self.workspace_id, variable)
        await ensure_values_only_update(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.VARIABLE,
            local_id=variable.id,
            fields_set=changed_fields(
                params.model_dump(exclude_unset=True),
                {
                    "name": variable.name,
                    "description": variable.description,
                    "environment": variable.environment,
                    "tags": variable.tags,
                },
            ),
            allowed_fields={"values"},
            current_keys=lambda: (variable.values or {}).keys(),
            requested_keys=params.values.keys() if params.values is not None else None,
        )
        update_fields = params.model_dump(exclude_unset=True)
        if values := update_fields.pop("values", None):
            variable.values = dict(values)
        for field, value in update_fields.items():
            setattr(variable, field, value)
        self.session.add(variable)
        await self.session.commit()
        await self.session.refresh(variable)
        return variable

    @require_scope("variable:delete")
    @audit_log(
        resource_type="workspace_variable",
        action="delete",
        attempt_metadata=_variable_delete_audit_details,
    )
    async def delete_variable(self, variable: WorkspaceVariable) -> None:
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.VARIABLE,
            local_id=variable.id,
        )
        await self.session.delete(variable)
        await self.session.commit()
