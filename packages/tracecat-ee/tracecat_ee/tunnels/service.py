"""Workspace network tunnel service."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import sqlalchemy as sa
import yaml
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.logger import audit_log
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.authz.controls import has_scope, require_scope
from tracecat.db.models import (
    Action,
    AgentPreset,
    MCPIntegration,
    Workflow,
    WorkflowDefinition,
    Workspace,
    WorkspaceTunnel,
    WorkspaceTunnelAgent,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import Page, PageParams, paginate
from tracecat.secrets.encryption import decrypt_value, encrypt_value
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat_ee.tunnels import native
from tracecat_ee.tunnels.gateways import (
    delete_gateway,
    gateway_ready,
    require_kubernetes_gateways,
    require_tunnel_server,
    sync_gateway,
)
from tracecat_ee.tunnels.pangolin import (
    PangolinAPI,
    PangolinError,
    PangolinSettings,
    managed_alias,
    resolve_pangolin_settings,
)
from tracecat_ee.tunnels.schemas import (
    ManagedTunnelCreate,
    ManagedTunnelCreated,
    NativeTunnelCreate,
    NativeTunnelCreated,
    NativeTunnelEnrollment,
    TunnelCreate,
    TunnelGatewayPolicyRead,
    TunnelProvider,
    TunnelRead,
    TunnelReference,
    TunnelReferenceKind,
    TunnelStatusRead,
    TunnelUpdate,
    serialize_endpoint,
    serialize_targets,
)
from tracecat_ee.tunnels.tokens import (
    TunnelTokenError,
    generate_gateway_key,
    unverified_policy_token_tunnel_id,
    verify_gateway_policy_token,
)


class TunnelDisabledError(Exception):
    """The tunnel is disabled or its organization lost the tunnels entitlement."""


class TunnelInUseError(Exception):
    """The tunnel cannot be deleted or renamed while resources reference it."""

    def __init__(self, message: str, referenced_by: list[TunnelReference]):
        super().__init__(message)
        self.referenced_by = referenced_by


async def get_gateway_policy(
    session: AsyncSession, token: str
) -> TunnelGatewayPolicyRead:
    """Return a tunnel's current policy to the gateway holding its gateway key.

    The gateway authenticates with a token signed by the tunnel's current
    gateway key, so a rotated key, a deleted tunnel, or a token for another
    tunnel all fail with ``TunnelTokenError``. The session must bypass RLS
    because gateways have no workspace role; the key check is the guard.
    """
    tunnel_id = unverified_policy_token_tunnel_id(token)
    result = await session.execute(
        select(WorkspaceTunnel, Workspace.organization_id)
        .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
        .where(WorkspaceTunnel.id == tunnel_id)
    )
    row = result.one_or_none()
    if row is None or row[0].encrypted_gateway_key is None:
        raise TunnelTokenError("Invalid gateway policy token")
    tunnel, organization_id = row
    gateway_key = decrypt_value(
        tunnel.encrypted_gateway_key, key=get_db_encryption_key()
    ).decode("utf-8")
    verify_gateway_policy_token(token, gateway_key=gateway_key, tunnel_id=tunnel.id)
    if not tunnel.enabled or not await is_org_entitled(
        session, organization_id, Entitlement.TUNNELS
    ):
        raise TunnelDisabledError("Tunnel is disabled")
    return TunnelGatewayPolicyRead(
        tunnel_id=tunnel.id,
        workspace_id=tunnel.workspace_id,
        allowed_targets=TunnelRead.from_database(tunnel).allowed_targets,
        managed=tunnel.managed,
    )


# Published ``ai.agent`` actions that route a tool through the ``$name`` tunnel.
_AGENT_TOOL_TUNNELS_PATH = (
    '$.actions[*] ? (@.action == "ai.agent").args.tool_tunnels.* ? (@ == $name)'
)


class TunnelsService(BaseWorkspaceService):
    """Manage network tunnels owned by the current workspace.

    Every lookup is filtered by the service role's workspace, so a tunnel ID or
    name from another workspace resolves to not found.
    """

    service_name = "tunnels"

    @require_scope("tunnel:read")
    async def list_tunnels(self, page: PageParams) -> Page[WorkspaceTunnel]:
        await self.require_entitlement(Entitlement.TUNNELS)
        stmt = select(WorkspaceTunnel).where(
            WorkspaceTunnel.workspace_id == self.workspace_id
        )
        return await paginate(
            self.session,
            stmt,
            page=page,
            order_by=(WorkspaceTunnel.created_at.asc(), WorkspaceTunnel.id.asc()),
        )

    @require_scope("tunnel:read")
    async def get_tunnel(self, tunnel_id: uuid.UUID) -> WorkspaceTunnel:
        await self.require_entitlement(Entitlement.TUNNELS)
        stmt = select(WorkspaceTunnel).where(
            WorkspaceTunnel.workspace_id == self.workspace_id,
            WorkspaceTunnel.id == tunnel_id,
        )
        result = await self.session.execute(stmt)
        if (tunnel := result.scalar_one_or_none()) is None:
            raise TracecatNotFoundError("Tunnel not found")
        return tunnel

    @require_scope("tunnel:read")
    async def get_tunnel_by_name(self, name: str) -> WorkspaceTunnel:
        await self.require_entitlement(Entitlement.TUNNELS)
        stmt = select(WorkspaceTunnel).where(
            WorkspaceTunnel.workspace_id == self.workspace_id,
            WorkspaceTunnel.name == name,
        )
        result = await self.session.execute(stmt)
        if (tunnel := result.scalar_one_or_none()) is None:
            raise TracecatNotFoundError(f"Tunnel {name!r} not found")
        return tunnel

    @require_scope("tunnel:create")
    @audit_log(resource_type="workspace_tunnel", action="create")
    async def create_tunnel(self, params: TunnelCreate) -> WorkspaceTunnel:
        await self.require_entitlement(Entitlement.TUNNELS)
        require_kubernetes_gateways()
        tunnel = WorkspaceTunnel(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            provider=params.provider.value,
            endpoint=serialize_endpoint(params.endpoint),
            client_id=params.client_id,
            encrypted_client_secret=self._encrypt_secret(
                params.client_secret.get_secret_value()
            ),
            allowed_targets=serialize_targets(params.allowed_targets),
            enabled=params.enabled,
        )
        # Tracecat runs the gateway, so it needs a key from the start.
        tunnel.encrypted_gateway_key = self._encrypt_secret(generate_gateway_key())
        self.session.add(tunnel)
        await self.session.commit()
        await self.session.refresh(tunnel)
        await sync_gateway(tunnel)
        return tunnel

    @require_scope("tunnel:update")
    @audit_log(resource_type="workspace_tunnel", action="update")
    async def update_tunnel(
        self, tunnel: WorkspaceTunnel, params: TunnelUpdate
    ) -> WorkspaceTunnel:
        await self.require_entitlement(Entitlement.TUNNELS)
        self._ensure_owned(tunnel)
        fields = params.model_fields_set
        pangolin_fields = {"endpoint", "client_id", "client_secret"}
        if tunnel.provider == TunnelProvider.NATIVE.value and fields & pangolin_fields:
            raise TracecatValidationError(
                "Native tunnels have no endpoint or credentials to change"
            )
        managed_fields = {*pangolin_fields, "allowed_targets"}
        if tunnel.managed and fields & managed_fields:
            raise TracecatValidationError(
                "Endpoint, credentials, and targets of a managed tunnel cannot be changed"
            )
        if "name" in fields and params.name is not None and params.name != tunnel.name:
            # Agents and workflows reference tunnels by name so they stay portable
            # across synced workspaces; a rename would silently break them.
            if referenced_by := [
                ref
                for ref in await self.list_tunnel_references(tunnel)
                if ref.kind.by_name
            ]:
                raise TunnelInUseError(
                    "Tunnel is referenced by name. Remove it from these resources "
                    "before renaming it.",
                    referenced_by,
                )
            tunnel.name = params.name
        if "description" in fields:
            tunnel.description = params.description
        if "endpoint" in fields and params.endpoint is not None:
            tunnel.endpoint = serialize_endpoint(params.endpoint)
        if "client_id" in fields and params.client_id is not None:
            tunnel.client_id = params.client_id
        if "client_secret" in fields and params.client_secret is not None:
            tunnel.encrypted_client_secret = self._encrypt_secret(
                params.client_secret.get_secret_value()
            )
        if "allowed_targets" in fields and params.allowed_targets is not None:
            tunnel.allowed_targets = serialize_targets(params.allowed_targets)
        if "enabled" in fields and params.enabled is not None:
            tunnel.enabled = params.enabled
        self.session.add(tunnel)
        await self.session.commit()
        await self.session.refresh(tunnel)
        await sync_gateway(tunnel)
        return tunnel

    def readable_references(
        self, references: list[TunnelReference]
    ) -> list[TunnelReference]:
        """Keep only references to resources the caller may read.

        ``tunnel:read`` alone must not reveal workflow, agent or integration
        names and IDs.
        """
        scopes = self.role.scopes or frozenset()
        return [ref for ref in references if has_scope(scopes, ref.kind.read_scope)]

    @require_scope("tunnel:read")
    async def list_tunnel_references(
        self, tunnel: WorkspaceTunnel, *, limit: int = 200
    ) -> list[TunnelReference]:
        """List resources that route through the tunnel, by ID or by name.

        Every query is filtered by workspace; MCP integrations use the indexed
        foreign key. ``limit`` caps each kind so large workspaces stay cheap.
        Only current preset versions are checked: an older version pinned by a
        workflow fails that tool call with a "not found" error instead.
        """
        self._ensure_owned(tunnel)
        references: list[TunnelReference] = []
        mcp_rows = await self.session.execute(
            select(MCPIntegration.id, MCPIntegration.name)
            .where(
                MCPIntegration.workspace_id == self.workspace_id,
                MCPIntegration.tunnel_id == tunnel.id,
            )
            .order_by(MCPIntegration.name)
            .limit(limit)
        )
        references.extend(
            TunnelReference(
                kind=TunnelReferenceKind.MCP_INTEGRATION, id=row.id, name=row.name
            )
            for row in mcp_rows
        )

        # ``jsonb_each_text`` raises on a JSON ``null``; expand objects only.
        tunnel_map = sa.case(
            (
                func.jsonb_typeof(AgentPreset.tool_tunnels) == "object",
                AgentPreset.tool_tunnels,
            )
        )
        tool_tunnels = func.jsonb_each_text(tunnel_map).table_valued("key", "value")
        preset_tools = (
            select(func.string_agg(tool_tunnels.c.key, ", "))
            .where(tool_tunnels.c.value == tunnel.name)
            .scalar_subquery()
        )
        preset_rows = await self.session.execute(
            select(AgentPreset.id, AgentPreset.name, preset_tools.label("tools"))
            .where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.deleted_at.is_(None),
                AgentPreset.tool_tunnels.is_not(None),
                preset_tools.is_not(None),
            )
            .order_by(AgentPreset.name)
            .limit(limit)
        )
        references.extend(
            TunnelReference(
                kind=TunnelReferenceKind.AGENT_PRESET,
                id=row.id,
                name=row.name,
                detail=row.tools,
            )
            for row in preset_rows
        )

        action_titles = (
            select(func.string_agg(Action.title, ", "))
            .where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == Workflow.id,
                Action.control_flow["tunnel"].astext == tunnel.name,
            )
            .scalar_subquery()
        )
        # Runs execute the published definition, which can differ from the draft.
        published = (
            select(WorkflowDefinition.id)
            .where(
                WorkflowDefinition.workspace_id == self.workspace_id,
                WorkflowDefinition.workflow_id == Workflow.id,
                WorkflowDefinition.version == Workflow.version,
                WorkflowDefinition.content.contains({"config": {"tunnel": tunnel.name}})
                | WorkflowDefinition.content.contains(
                    {"actions": [{"tunnel": tunnel.name}]}
                )
                | func.jsonb_path_exists(
                    WorkflowDefinition.content,
                    sa.cast(_AGENT_TOOL_TUNNELS_PATH, JSONPATH),
                    func.jsonb_build_object("name", tunnel.name),
                ),
            )
            .exists()
        )
        agent_actions = await self._agent_actions_with_tool_tunnel(tunnel.name)
        workflow_rows = await self.session.execute(
            select(
                Workflow.id,
                Workflow.title,
                Workflow.config["tunnel"].astext.label("default_tunnel"),
                action_titles.label("actions"),
                published.label("published"),
            )
            .where(
                Workflow.workspace_id == self.workspace_id,
                (Workflow.config["tunnel"].astext == tunnel.name)
                | action_titles.is_not(None)
                | Workflow.id.in_(agent_actions)
                | published,
            )
            .order_by(Workflow.title)
            .limit(limit)
        )
        for row in workflow_rows:
            parts = []
            if row.default_tunnel == tunnel.name:
                parts.append("Workflow default")
            if row.actions:
                parts.append(row.actions)
            if titles := agent_actions.get(row.id):
                parts.append(", ".join(titles))
            if row.published:
                parts.append("Published version")
            references.append(
                TunnelReference(
                    kind=TunnelReferenceKind.WORKFLOW,
                    id=row.id,
                    name=row.title,
                    detail="; ".join(parts) or None,
                )
            )
        return references

    async def _agent_actions_with_tool_tunnel(
        self, name: str
    ) -> dict[uuid.UUID, list[str]]:
        """Draft ``ai.agent`` actions that route a tool through the named tunnel.

        Action inputs are YAML text, so rows are prefiltered by substring and
        then parsed.
        """
        rows = await self.session.execute(
            select(Action.workflow_id, Action.title, Action.inputs)
            .where(
                Action.workspace_id == self.workspace_id,
                Action.type == "ai.agent",
                Action.inputs.contains(name, autoescape=True),
            )
            .order_by(Action.title)
        )
        titles: dict[uuid.UUID, list[str]] = {}
        for workflow_id, title, inputs in rows.tuples().all():
            try:
                args = yaml.safe_load(inputs)
            except yaml.YAMLError:
                continue
            tool_tunnels = args.get("tool_tunnels") if isinstance(args, dict) else None
            if isinstance(tool_tunnels, dict) and name in tool_tunnels.values():
                titles.setdefault(workflow_id, []).append(title)
        return titles

    @require_scope("tunnel:delete")
    @audit_log(resource_type="workspace_tunnel", action="delete")
    async def delete_tunnel(self, tunnel: WorkspaceTunnel) -> None:
        await self.require_entitlement(Entitlement.TUNNELS)
        self._ensure_owned(tunnel)
        if referenced_by := await self.list_tunnel_references(tunnel):
            raise TunnelInUseError(
                "Tunnel is in use. Remove it from these resources first.",
                referenced_by,
            )
        if tunnel.managed:
            await self._delete_managed_resources(tunnel)
        tunnel_id = tunnel.id
        await self.session.delete(tunnel)
        await self.session.commit()
        await delete_gateway(tunnel_id)

    @require_scope("tunnel:update")
    @audit_log(resource_type="workspace_tunnel", action="update")
    async def issue_gateway_key(self, tunnel: WorkspaceTunnel) -> str:
        """Issue a new gateway key, revoking any previous one. Returns it once."""
        await self.require_entitlement(Entitlement.TUNNELS)
        require_kubernetes_gateways()
        self._ensure_owned(tunnel)
        if tunnel.provider == TunnelProvider.NATIVE.value:
            raise TracecatValidationError("Native tunnels have no gateway key")
        gateway_key = generate_gateway_key()
        tunnel.encrypted_gateway_key = self._encrypt_secret(gateway_key)
        self.session.add(tunnel)
        await self.session.commit()
        await self.session.refresh(tunnel)
        await sync_gateway(tunnel)
        return gateway_key

    @require_scope("tunnel:read")
    async def get_gateway_key(self, tunnel: WorkspaceTunnel) -> str:
        """Return the tunnel's gateway key for signing proxy tokens."""
        await self.require_entitlement(Entitlement.TUNNELS)
        self._ensure_owned(tunnel)
        if tunnel.encrypted_gateway_key is None:
            raise TracecatValidationError(
                f"Tunnel {tunnel.name!r} has no gateway key. Issue one first."
            )
        return decrypt_value(
            tunnel.encrypted_gateway_key, key=get_db_encryption_key()
        ).decode("utf-8")

    @require_scope("tunnel:create")
    @audit_log(resource_type="workspace_tunnel", action="create")
    async def create_managed_tunnel(
        self, params: ManagedTunnelCreate
    ) -> ManagedTunnelCreated:
        """Provision a Pangolin site, machine client, and resources for a new tunnel.

        Each target becomes a private host resource that only this tunnel's
        machine client can use. Anything created in Pangolin is rolled back if
        a later step fails.
        """
        await self.require_entitlement(Entitlement.TUNNELS)
        require_kubernetes_gateways()
        settings = await self._pangolin_settings()
        tunnel_id = uuid.uuid4()
        label = f"tracecat-{self.workspace_id}-{params.name}"
        created_resources: list[int] = []
        site_id: int | None = None
        client_id: int | None = None
        async with PangolinAPI(settings) as api:
            try:
                site = await api.create_site(label)
                site_id = site.site_id
                client = await api.create_machine_client(label)
                client_id = client.client_id
                resource_ids: dict[str, int] = {}
                for target in params.allowed_targets:
                    resource_id = await api.create_host_resource(
                        name=f"{label}-{target.host}",
                        site_id=site.site_id,
                        destination=target.host,
                        tcp_ports=target.ports,
                        client_id=client.client_id,
                        alias=managed_alias(tunnel_id, target.host),
                    )
                    created_resources.append(resource_id)
                    resource_ids[target.host] = resource_id
                tunnel = WorkspaceTunnel(
                    id=tunnel_id,
                    workspace_id=self.workspace_id,
                    name=params.name,
                    description=params.description,
                    provider="pangolin",
                    endpoint=settings.endpoint,
                    client_id=client.credentials.id,
                    encrypted_client_secret=self._encrypt_secret(
                        client.credentials.secret
                    ),
                    allowed_targets=serialize_targets(params.allowed_targets),
                    enabled=True,
                    managed=True,
                    encrypted_gateway_key=self._encrypt_secret(generate_gateway_key()),
                    pangolin_site_id=site.site_id,
                    pangolin_client_id=client.client_id,
                    pangolin_resource_ids=resource_ids,
                )
                self.session.add(tunnel)
                await self.session.commit()
            except BaseException:
                await self.session.rollback()
                await self._cleanup_pangolin(api, created_resources, client_id, site_id)
                raise
        await self.session.refresh(tunnel)
        await sync_gateway(tunnel)
        command = (
            f"newt --id {site.credentials.id} --secret {site.credentials.secret}"
            f" --endpoint {settings.endpoint}"
        )
        return ManagedTunnelCreated(
            tunnel=TunnelRead.from_database(tunnel),
            site_id=site.credentials.id,
            site_secret=site.credentials.secret,
            site_endpoint=settings.endpoint,
            site_install_command=command,
        )

    @require_scope("tunnel:create")
    @audit_log(resource_type="workspace_tunnel", action="create")
    async def create_native_tunnel(
        self, params: NativeTunnelCreate
    ) -> NativeTunnelCreated:
        """Create a native tunnel and its first one-time enrollment code.

        Only a hash of the code is stored; the code and install commands are
        returned once.
        """
        await self.require_entitlement(Entitlement.TUNNELS)
        require_tunnel_server()
        code = native.new_enroll_code()
        tunnel = WorkspaceTunnel(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            provider=TunnelProvider.NATIVE.value,
            allowed_targets=serialize_targets(params.allowed_targets),
            enabled=True,
        )
        self.session.add(tunnel)
        await self.session.flush()
        self.session.add(
            WorkspaceTunnelAgent(
                workspace_id=self.workspace_id,
                tunnel_id=tunnel.id,
                enroll_code_hash=code.code_hash,
                enroll_code_expires_at=code.expires_at,
            )
        )
        await self.session.commit()
        await self.session.refresh(tunnel)
        enrollment = await native.build_enrollment(
            self.session, tunnel_id=tunnel.id, code=code
        )
        return NativeTunnelCreated(
            tunnel=TunnelRead.from_database(tunnel), enrollment=enrollment
        )

    @require_scope("tunnel:update")
    @audit_log(resource_type="workspace_tunnel", action="update")
    async def issue_enroll_code(
        self, tunnel: WorkspaceTunnel
    ) -> NativeTunnelEnrollment:
        """Issue a new enrollment code for a native tunnel, replacing any unused one.

        The agent's current certificate keeps working until a site enrolls with
        the new code; enrolling revokes it.
        """
        await self.require_entitlement(Entitlement.TUNNELS)
        require_tunnel_server()
        self._ensure_owned(tunnel)
        if tunnel.provider != TunnelProvider.NATIVE.value:
            raise TracecatValidationError("Only native tunnels use enrollment codes")
        code = native.new_enroll_code()
        agent = (
            await self.session.execute(
                select(WorkspaceTunnelAgent).where(
                    WorkspaceTunnelAgent.workspace_id == self.workspace_id,
                    WorkspaceTunnelAgent.tunnel_id == tunnel.id,
                )
            )
        ).scalar_one_or_none()
        if agent is None:
            agent = WorkspaceTunnelAgent(
                workspace_id=self.workspace_id, tunnel_id=tunnel.id
            )
        agent.enroll_code_hash = code.code_hash
        agent.enroll_code_expires_at = code.expires_at
        self.session.add(agent)
        await self.session.commit()
        return await native.build_enrollment(
            self.session, tunnel_id=tunnel.id, code=code
        )

    @require_scope("tunnel:read")
    async def get_tunnel_status(self, tunnel: WorkspaceTunnel) -> TunnelStatusRead:
        await self.require_entitlement(Entitlement.TUNNELS)
        self._ensure_owned(tunnel)
        if tunnel.provider == TunnelProvider.NATIVE.value:
            status = await native.read_server_status(self.session)
            return TunnelStatusRead(
                tunnel_id=tunnel.id,
                managed=tunnel.managed,
                site_online=status.site_online(tunnel.id) if status else False,
                gateway_ready=None,
            )
        site_online: bool | None = None
        if tunnel.managed and tunnel.pangolin_site_id is not None:
            async with PangolinAPI(await self._pangolin_settings()) as api:
                site_online = await api.site_online(tunnel.pangolin_site_id)
        return TunnelStatusRead(
            tunnel_id=tunnel.id,
            managed=tunnel.managed,
            site_online=site_online,
            gateway_ready=await gateway_ready(tunnel.id),
        )

    async def _pangolin_settings(self) -> PangolinSettings:
        settings = await resolve_pangolin_settings()
        if settings is None:
            raise TracecatValidationError(
                "Managed tunnels are not configured for this deployment"
            )
        return settings

    async def _delete_managed_resources(self, tunnel: WorkspaceTunnel) -> None:
        async with PangolinAPI(await self._pangolin_settings()) as api:
            await self._cleanup_pangolin(
                api,
                list((tunnel.pangolin_resource_ids or {}).values()),
                tunnel.pangolin_client_id,
                tunnel.pangolin_site_id,
                raise_errors=True,
            )

    async def _cleanup_pangolin(
        self,
        api: PangolinAPI,
        resource_ids: list[int],
        client_id: int | None,
        site_id: int | None,
        *,
        raise_errors: bool = False,
    ) -> None:
        steps: list[tuple[Callable[[int], Awaitable[None]], int]] = [
            (api.delete_resource, r) for r in resource_ids
        ]
        if client_id is not None:
            steps.append((api.delete_client, client_id))
        if site_id is not None:
            steps.append((api.delete_site, site_id))
        for delete, object_id in steps:
            try:
                await delete(object_id)
            except PangolinError as exc:
                self.logger.warning(
                    "Failed to delete Pangolin object",
                    object_id=object_id,
                    error=str(exc),
                )
                if raise_errors:
                    raise

    def _ensure_owned(self, tunnel: WorkspaceTunnel) -> None:
        if tunnel.workspace_id != self.workspace_id:
            raise TracecatNotFoundError("Tunnel not found")

    @staticmethod
    def _encrypt_secret(value: str) -> bytes:
        return encrypt_value(value.encode("utf-8"), key=get_db_encryption_key())
