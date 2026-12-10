"""Graph service for workflow graph operations.

Implements the canonical graph API with optimistic concurrency.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from fastapi import HTTPException, status
from sqlalchemy import column, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tracecat.agent.types import clamp_agent_timeout_seconds
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.logger import AuditEventDetails, audit_log
from tracecat.auth.types import Role
from tracecat.db.models import Action, Workflow
from tracecat.dsl.common import UpstreamEdgeDataValidator
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.view import RFGraph
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.guard import ensure_unmanaged
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.events.types import DRAFT_SECTIONS
from tracecat.workflow.management.layout import (
    GeneratedWorkflowLayout,
    WorkflowActionLayoutInput,
    auto_generate_layout,
)
from tracecat.workflow.management.schemas import (
    AddEdgePayload,
    AddNodePayload,
    DeleteEdgePayload,
    DeleteNodePayload,
    GraphOperation,
    GraphResponse,
    MoveNodesPayload,
    UpdateNodePayload,
    UpdateTriggerPositionPayload,
    UpdateViewportPayload,
)
from tracecat.workspace_sync.enums import SyncResourceType

type EdgeSourceType = Literal["trigger", "udf"]
type EdgeHandle = Literal["success", "error"]

_STRUCTURAL_OPERATION_TYPES = {
    "add_node",
    "update_node",
    "delete_node",
    "add_edge",
    "delete_edge",
}


@dataclass(frozen=True, slots=True)
class EdgeDedupKey:
    source_id: str
    source_type: EdgeSourceType
    source_handle: EdgeHandle | None


class _ActionNodeUpdateValues(TypedDict, total=False):
    """Columns updated by ``WorkflowGraphService._update_node``."""

    title: str
    description: str
    inputs: str
    control_flow: dict[str, Any]


def _normalize_agent_control_flow(
    action_type: str, control_flow: dict[str, Any]
) -> dict[str, Any]:
    """Persist agent timeouts already normalized so stored always equals
    executed, regardless of which write surface supplied the value. Absent
    or malformed timeouts get the deployment default; explicit values clamp
    to the deployment bounds. Non-agent actions pass through untouched."""
    if not PlatformAction.is_agent(action_type):
        return control_flow
    retry_policy = dict(control_flow.get("retry_policy") or {})
    timeout = retry_policy.get("timeout")
    retry_policy["timeout"] = clamp_agent_timeout_seconds(
        timeout if isinstance(timeout, int) and not isinstance(timeout, bool) else None
    )
    return {**control_flow, "retry_policy": retry_policy}


class WorkflowGraphService(BaseWorkspaceService):
    """Service for graph operations on workflows."""

    service_name = "workflow_graph"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.events = WorkflowEventsService(session, role=self.role)

    _STRUCTURAL_OPS = _STRUCTURAL_OPERATION_TYPES

    def _graph_audit_details(
        self,
        workflow_id: WorkflowID,
        base_version: int,
        operations: list[GraphOperation],
    ) -> AuditEventDetails:
        changed_fields = sorted(
            {
                (
                    "definition"
                    if operation.type in _STRUCTURAL_OPERATION_TYPES
                    else "layout"
                )
                for operation in operations
            }
        )
        return AuditEventDetails(data={"changed_fields": changed_fields})

    # Gradual form: a named signature fails pyright's name check; _graph_audit_details keeps P pinned.
    @staticmethod
    def _graph_audit_result(
        result: GraphResponse | None, *args: Any, **kwargs: Any
    ) -> AuditEventDetails:
        return AuditEventDetails(
            status=(
                AuditEventStatus.SUCCESS
                if result is not None
                else AuditEventStatus.FAILURE
            )
        )

    async def get_graph(self, workflow_id: WorkflowID) -> GraphResponse | None:
        """Get the canonical graph projection from Actions.

        Builds the graph using RFGraph.from_actions() - Actions are the
        single source of truth.
        """
        workflow_uuid = WorkflowUUID.new(workflow_id)

        # Load workflow with actions
        stmt = (
            select(Workflow)
            .options(selectinload(Workflow.actions))
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_uuid,
            )
        )
        result = await self.session.execute(stmt)
        workflow = result.scalar_one_or_none()

        if workflow is None:
            return None

        # Build canonical graph from Actions
        graph = RFGraph.from_actions(workflow, workflow.actions)

        return GraphResponse(
            version=workflow.graph_version,
            nodes=[node.model_dump(by_alias=True) for node in graph.nodes],
            edges=[edge.model_dump(by_alias=True) for edge in graph.edges],
            viewport={
                "x": workflow.viewport_x,
                "y": workflow.viewport_y,
                "zoom": workflow.viewport_zoom,
            },
        )

    async def preview_auto_layout(
        self, workflow_id: WorkflowID
    ) -> GraphResponse | None:
        """Return the graph with auto-layout positions applied, without saving.

        Lets users without ``workflow:update`` tidy the canvas in their own view.
        """
        graph = await self.get_graph(workflow_id)
        if graph is None:
            return None

        workflow_uuid = WorkflowUUID.new(workflow_id)
        result = await self.session.execute(
            select(Action).where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow_uuid,
            )
        )
        layout = self._generate_layout(result.scalars().all())
        positions = {
            str(position["ref"]): {"x": position["x"], "y": position["y"]}
            for position in layout["actions"]
        }
        trigger_position = {
            "x": layout["trigger"]["x"],
            "y": layout["trigger"]["y"],
        }
        nodes: list[dict[str, Any]] = []
        for node in graph.nodes:
            if node.get("type") == "trigger":
                position = trigger_position
            else:
                position = positions.get(str(node["id"]))
            nodes.append({**node, "position": position} if position else node)
        return graph.model_copy(update={"nodes": nodes})

    @audit_log(
        resource_type="workflow",
        action="update",
        attempt_metadata=_graph_audit_details,
        terminal_metadata=_graph_audit_result,
    )
    async def apply_operations(
        self,
        workflow_id: WorkflowID,
        base_version: int,
        operations: list[GraphOperation],
    ) -> GraphResponse | None:
        """Apply graph operations with optimistic concurrency.

        Returns 409 if base_version doesn't match current graph_version.
        """
        workflow_uuid = WorkflowUUID.new(workflow_id)
        # Load workflow with FOR UPDATE lock
        stmt = (
            select(Workflow)
            .options(selectinload(Workflow.actions))
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_uuid,
            )
            .with_for_update()
        )
        result = await self.session.execute(stmt)
        workflow = result.scalar_one_or_none()

        if workflow is None:
            return None
        return await self.apply_operations_to_locked_workflow(
            workflow,
            base_version=base_version,
            operations=operations,
        )

    async def apply_operations_to_locked_workflow(
        self,
        workflow: Workflow,
        *,
        base_version: int,
        operations: list[GraphOperation],
    ) -> GraphResponse:
        """Apply operations to a workflow locked by the caller.

        This compositional entry point does not perform another lookup or emit
        an independent audit event. The caller owns the workflow lock and the
        surrounding operation's audit lifecycle.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=workflow.id,
        )

        # Check version for optimistic concurrency
        if workflow.graph_version != base_version:
            # Return 409 with latest graph
            graph = RFGraph.from_actions(workflow, workflow.actions)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "Version conflict",
                    "current_version": workflow.graph_version,
                    "graph": GraphResponse(
                        version=workflow.graph_version,
                        nodes=[
                            node.model_dump(by_alias=True, mode="json")
                            for node in graph.nodes
                        ],
                        edges=[
                            edge.model_dump(by_alias=True, mode="json")
                            for edge in graph.edges
                        ],
                        viewport={
                            "x": workflow.viewport_x,
                            "y": workflow.viewport_y,
                            "zoom": workflow.viewport_zoom,
                        },
                    ).model_dump(mode="json"),
                },
            )

        structural = any(self._is_structural(op) for op in operations)
        # Layout-only operations are not activity.
        recording = (
            self.events.recording_update(WorkflowUUID.new(workflow.id), DRAFT_SECTIONS)
            if structural
            else nullcontext()
        )
        async with recording:
            for op in operations:
                await self._apply_operation(workflow, op)

            # Increment graph version only for structural mutations
            # Don't call session.add() - workflow is already tracked and dirty attributes
            # will be flushed on commit. Explicit add() causes cascade issues with deleted actions.
            if structural:
                workflow.graph_version += 1
        await self.session.commit()

        # Refresh to get updated actions
        await self.session.refresh(workflow, ["actions"])

        # Return updated graph
        graph = RFGraph.from_actions(workflow, workflow.actions)

        return GraphResponse(
            version=workflow.graph_version,
            nodes=[node.model_dump(by_alias=True) for node in graph.nodes],
            edges=[edge.model_dump(by_alias=True) for edge in graph.edges],
            viewport={
                "x": workflow.viewport_x,
                "y": workflow.viewport_y,
                "zoom": workflow.viewport_zoom,
            },
        )

    async def _apply_operation(self, workflow: Workflow, op: GraphOperation) -> None:
        """Apply a single graph operation."""
        match op.type:
            case "add_node":
                await self._add_node(workflow, AddNodePayload(**op.payload))
            case "update_node":
                await self._update_node(workflow, UpdateNodePayload(**op.payload))
            case "delete_node":
                await self._delete_node(workflow, DeleteNodePayload(**op.payload))
            case "add_edge":
                await self._add_edge(workflow, AddEdgePayload(**op.payload))
            case "delete_edge":
                await self._delete_edge(workflow, DeleteEdgePayload(**op.payload))
            case "move_nodes":
                await self._move_nodes(workflow, MoveNodesPayload(**op.payload))
            case "update_trigger_position":
                await self._update_trigger_position(
                    workflow, UpdateTriggerPositionPayload(**op.payload)
                )
            case "update_viewport":
                await self._update_viewport(
                    workflow, UpdateViewportPayload(**op.payload)
                )
            case "auto_layout":
                await self._auto_layout(workflow)
            case _:
                raise ValueError(f"Unknown operation type: {op.type}")

    @classmethod
    def _is_structural(cls, op: GraphOperation) -> bool:
        """Return True if the operation mutates graph semantics.

        Layout-only operations (move, trigger position, auto-layout) do not
        increment graph_version.
        """

        return op.type in cls._STRUCTURAL_OPS

    async def _add_node(self, workflow: Workflow, payload: AddNodePayload) -> None:
        """Add a new action node."""
        control_flow = _normalize_agent_control_flow(
            payload.type, dict(payload.control_flow or {})
        )
        action = Action(
            workspace_id=self.workspace_id,
            workflow_id=workflow.id,
            type=payload.type,
            title=payload.title,
            description=payload.description or "",
            inputs=payload.inputs or "",
            control_flow=control_flow,
            position_x=payload.position_x,
            position_y=payload.position_y,
            upstream_edges=[],  # New nodes start as entrypoints
        )
        self.session.add(action)
        await self.session.flush()

    async def _update_node(
        self, workflow: Workflow, payload: UpdateNodePayload
    ) -> None:
        """Update an existing action node."""
        update_values: _ActionNodeUpdateValues = {}
        if payload.title is not None:
            update_values["title"] = payload.title
        if payload.description is not None:
            update_values["description"] = payload.description
        if payload.inputs is not None:
            update_values["inputs"] = payload.inputs
        if payload.control_flow is not None:
            update_values["control_flow"] = payload.control_flow

        if not update_values:
            return

        if "control_flow" in update_values:
            action_type = await self.session.scalar(
                select(Action.type).where(
                    Action.workspace_id == self.workspace_id,
                    Action.workflow_id == workflow.id,
                    Action.id == payload.action_id,
                )
            )
            if action_type is not None:
                update_values["control_flow"] = _normalize_agent_control_flow(
                    action_type,
                    update_values["control_flow"],
                )

        stmt = (
            update(Action)
            .where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
                Action.id == payload.action_id,
            )
            .values(**update_values)
        )
        await self.session.execute(stmt)

    async def _delete_node(
        self, workflow: Workflow, payload: DeleteNodePayload
    ) -> None:
        """Delete an action node and clean up downstream edges."""
        deleted_action_id = str(payload.action_id)

        # Build JSONB subquery to filter out edges referencing deleted action
        elem = (
            func.jsonb_array_elements(Action.upstream_edges)
            .table_valued(column("value", JSONB))
            .alias("elem")
        )

        filtered_edges = (
            select(
                func.coalesce(
                    func.jsonb_agg(elem.c.value),
                    literal([], type_=JSONB),
                )
            )
            .where(elem.c.value["source_id"].astext != deleted_action_id)
            .correlate(Action)
            .scalar_subquery()
        )

        # Update all actions to remove edges referencing deleted action
        update_stmt = (
            update(Action)
            .where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
            )
            .values(upstream_edges=filtered_edges)
        )
        await self.session.execute(update_stmt)

        # Delete the action
        delete_stmt = delete(Action).where(
            Action.workspace_id == self.workspace_id,
            Action.workflow_id == workflow.id,
            Action.id == payload.action_id,
        )
        await self.session.execute(delete_stmt)

    @staticmethod
    def _edge_dedup_key(
        source_id: str,
        source_type: EdgeSourceType,
        source_handle: EdgeHandle | None,
    ) -> EdgeDedupKey:
        """Canonical key used to dedupe upstream edges.

        Trigger edges have no handle; udf edges with a missing handle are
        treated as the implicit "success" default so legacy data dedupes
        correctly against newly-written edges.
        """
        if source_type == "udf":
            return EdgeDedupKey(source_id, source_type, source_handle or "success")
        return EdgeDedupKey(source_id, source_type, None)

    @classmethod
    def _stored_edge_dedup_key(cls, edge: dict[str, Any]) -> EdgeDedupKey | None:
        source_id = edge.get("source_id")
        if not isinstance(source_id, str):
            return None

        source_type: EdgeSourceType
        match edge.get("source_type"):
            case "trigger":
                source_type = "trigger"
            case "udf":
                source_type = "udf"
            case _:
                source_type = "trigger" if source_id.startswith("trigger-") else "udf"

        source_handle: EdgeHandle | None
        match edge.get("source_handle"):
            case "success":
                source_handle = "success"
            case "error":
                source_handle = "error"
            case _:
                source_handle = None

        return cls._edge_dedup_key(source_id, source_type, source_handle)

    async def _add_edge(self, workflow: Workflow, payload: AddEdgePayload) -> None:
        """Add an edge between two nodes.

        Supports both trigger and action sources. Validates source exists.
        Dedupes by (source_id, source_type, source_handle) so success and
        error edges between the same pair can coexist.
        """
        # Validate source based on type
        if payload.source_type == "udf":
            # Verify source action exists
            source_exists = await self.session.execute(
                select(Action.id).where(
                    Action.workspace_id == self.workspace_id,
                    Action.workflow_id == workflow.id,
                    Action.id == payload.source_id,
                )
            )
            if source_exists.scalar_one_or_none() is None:
                raise ValueError(f"Source action {payload.source_id} not found")
        elif payload.source_type == "trigger":
            # Validate trigger ID matches workflow
            expected_trigger_id = f"trigger-{workflow.id}"
            if payload.source_id != expected_trigger_id:
                raise ValueError(
                    f"Invalid trigger ID: {payload.source_id}, expected {expected_trigger_id}"
                )

        # Get target action
        target_result = await self.session.execute(
            select(Action).where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
                Action.id == payload.target_id,
            )
        )
        target_action = target_result.scalar_one_or_none()
        if target_action is None:
            raise ValueError(f"Target action {payload.target_id} not found")

        new_key = self._edge_dedup_key(
            payload.source_id, payload.source_type, payload.source_handle
        )

        # Build the new edge
        new_edge: dict[str, Any] = {
            "source_id": payload.source_id,
            "source_type": payload.source_type,
        }
        if payload.source_type == "udf":
            new_edge["source_handle"] = new_key.source_handle

        edges = target_action.upstream_edges or []
        filtered_edges = [e for e in edges if self._stored_edge_dedup_key(e) != new_key]
        filtered_edges.append(new_edge)

        target_action.upstream_edges = filtered_edges
        self.session.add(target_action)

    async def _delete_edge(
        self, workflow: Workflow, payload: DeleteEdgePayload
    ) -> None:
        """Delete an edge between two nodes.

        Matches on (source_id, source_type, source_handle) so deleting one
        handle leaves the other intact when both exist for the same pair.
        """
        # Get target action
        target_result = await self.session.execute(
            select(Action).where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
                Action.id == payload.target_id,
            )
        )
        target_action = target_result.scalar_one_or_none()
        if target_action is None:
            raise ValueError(f"Target action {payload.target_id} not found")

        target_key = self._edge_dedup_key(
            payload.source_id, payload.source_type, payload.source_handle
        )

        edges = target_action.upstream_edges or []
        target_action.upstream_edges = [
            e for e in edges if self._stored_edge_dedup_key(e) != target_key
        ]
        self.session.add(target_action)

    async def _move_nodes(self, workflow: Workflow, payload: MoveNodesPayload) -> None:
        """Batch update node positions (layout only)."""
        for pos in payload.positions:
            action_id = pos.get("action_id")
            x = pos.get("x")
            y = pos.get("y")
            if action_id is None or x is None or y is None:
                continue

            stmt = (
                update(Action)
                .where(
                    Action.workspace_id == self.workspace_id,
                    Action.workflow_id == workflow.id,
                    Action.id == action_id,
                )
                .values(position_x=x, position_y=y)
            )
            await self.session.execute(stmt)

    @staticmethod
    def _layout_input(action: Action) -> WorkflowActionLayoutInput:
        depends_on: list[str] = []
        for edge_data in action.upstream_edges or []:
            edge = UpstreamEdgeDataValidator.validate_python(edge_data)
            if edge.get("source_type", "udf") != "udf":
                continue
            source_id = edge["source_id"]
            if edge.get("source_handle") == "error":
                depends_on.append(f"{source_id}.error")
            else:
                depends_on.append(source_id)
        return {"ref": str(action.id), "depends_on": depends_on}

    @classmethod
    def _generate_layout(cls, actions: Sequence[Action]) -> GeneratedWorkflowLayout:
        return auto_generate_layout([cls._layout_input(action) for action in actions])

    async def _auto_layout(self, workflow: Workflow) -> None:
        """Re-position the trigger and every action with the shared auto-layout.

        Actions are re-read from the database so nodes and edges changed by
        earlier operations in the same batch are included.
        """
        await self.session.flush()
        result = await self.session.execute(
            select(Action)
            .where(
                Action.workspace_id == self.workspace_id,
                Action.workflow_id == workflow.id,
            )
            .execution_options(populate_existing=True)
        )
        actions = result.scalars().all()
        actions_by_id = {str(action.id): action for action in actions}
        layout = self._generate_layout(actions)
        for position in layout["actions"]:
            action = actions_by_id[position["ref"]]
            action.position_x = position["x"]
            action.position_y = position["y"]
        workflow.trigger_position_x = layout["trigger"]["x"]
        workflow.trigger_position_y = layout["trigger"]["y"]
        self.session.add(workflow)

    async def _update_trigger_position(
        self, workflow: Workflow, payload: UpdateTriggerPositionPayload
    ) -> None:
        """Update trigger node position."""
        workflow.trigger_position_x = payload.x
        workflow.trigger_position_y = payload.y
        self.session.add(workflow)

    async def _update_viewport(
        self, workflow: Workflow, payload: UpdateViewportPayload
    ) -> None:
        """Update viewport position and zoom."""
        workflow.viewport_x = payload.x
        workflow.viewport_y = payload.y
        workflow.viewport_zoom = payload.zoom
        self.session.add(workflow)
