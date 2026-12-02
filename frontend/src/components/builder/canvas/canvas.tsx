import {
  applyEdgeChanges,
  applyNodeChanges,
  Background,
  type Connection,
  ConnectionLineType,
  Controls,
  type Edge,
  type EdgeChange,
  type FitViewOptions,
  MarkerType,
  type Node,
  type NodeChange,
  type NodeRemoveChange,
  type OnConnectStartParams,
  Panel,
  ReactFlow,
  type ReactFlowInstance,
  useReactFlow,
  type Viewport,
  type XYPosition,
} from "@xyflow/react"
import { useTheme } from "next-themes"
import React, {
  type SetStateAction,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react"
import { v4 as uuid4 } from "uuid"

import "@xyflow/react/dist/style.css"

import { MoveVerticalIcon, PlusIcon } from "lucide-react"
import type {
  GraphOperation,
  GraphResponse,
  RegistryActionReadMinimal,
} from "@/client"
import { graphPreviewAutoLayout } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import actionNode, {
  type ActionNodeData,
  type ActionNodeType,
} from "@/components/builder/canvas/action-node"
import {
  CanvasToolbar,
  ToggleConditionsButton,
} from "@/components/builder/canvas/canvas-toolbar"
import { DeleteActionNodeDialog } from "@/components/builder/canvas/delete-node-dialog"
import selectorNode, {
  type SelectorNodeData,
  type SelectorNodeType,
  SelectorTypename,
} from "@/components/builder/canvas/selector-node"
import triggerNode, {
  type TriggerNodeData,
  type TriggerNodeType,
  TriggerTypename,
} from "@/components/builder/canvas/trigger-node"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { useToast } from "@/components/ui/use-toast"
import { useGraph, useGraphOperations } from "@/lib/hooks"
import { useWorkflowBuilder } from "@/providers/builder"
import { useWorkflow } from "@/providers/workflow"
import { mergeHydratedEdges, mergeHydratedNodes } from "./graph-layout"

/** Vertical gap between nodes added together from the toolbar, in flow units. */
const NODE_STACK_OFFSET = 120

const defaultNodeWidth = 172
const defaultNodeHeight = 36

const fitViewOptions: FitViewOptions = {
  minZoom: 0.75,
  maxZoom: 1,
}

// Embedded surfaces (e.g. the workflow artifact panel) start further out so a
// small graph (or a lone trigger) doesn't fill the panel.
const embeddedFitViewOptions: FitViewOptions = {
  minZoom: 0.25,
  maxZoom: 0.6,
}

const getId = () => uuid4()

export type NodeTypename = "udf" | "trigger" | "selector"
export type NodeType = ActionNodeType | TriggerNodeType | SelectorNodeType
export type NodeData = ActionNodeData | TriggerNodeData | SelectorNodeData

export const invincibleNodeTypes: readonly string[] = [TriggerTypename]
export const ephemeralNodeTypes: readonly string[] = [SelectorTypename]

const nodeTypes = {
  udf: actionNode,
  trigger: triggerNode,
  selector: selectorNode,
}

const defaultEdgeOptions = {
  type: "smoothstep",
  markerEnd: {
    type: MarkerType.ArrowClosed,
  },
  style: { strokeWidth: 2 },
  pathOptions: {
    borderRadius: 20,
  },
}

type CanvasGraphState = {
  nodes: Node[]
  edges: Edge[]
}

function resolveStateAction<T>(value: SetStateAction<T>, current: T): T {
  return typeof value === "function"
    ? (value as (current: T) => T)(current)
    : value
}

function removeEphemeralGraphElements({
  nodes,
  edges,
}: CanvasGraphState): CanvasGraphState {
  const ephemeralNodeIds = new Set(
    nodes.filter((node) => isEphemeral(node)).map((node) => node.id)
  )
  if (ephemeralNodeIds.size === 0) {
    return { nodes, edges }
  }

  return {
    nodes: nodes.filter((node) => !isEphemeral(node)),
    edges: edges.filter(
      (edge) =>
        !ephemeralNodeIds.has(edge.source) && !ephemeralNodeIds.has(edge.target)
    ),
  }
}

export function isInvincible(node: Node | Node<NodeData>): boolean {
  return invincibleNodeTypes.includes(node?.type as string)
}
export function isEphemeral(node: Node | Node<NodeData>): boolean {
  return ephemeralNodeTypes.includes(node?.type as string)
}

export interface WorkflowCanvasRef {
  centerOnNode: (nodeId: string) => void
}

export const WorkflowCanvas = React.forwardRef<
  WorkflowCanvasRef,
  React.ComponentPropsWithoutRef<typeof ReactFlow> & { embedded?: boolean }
>(({ embedded = false }, ref) => {
  const activeFitViewOptions = embedded
    ? embeddedFitViewOptions
    : fitViewOptions
  const containerRef = useRef<HTMLDivElement>(null)
  const connectingNodeId = useRef<string | null>(null)
  const connectingHandleId = useRef<string | null>(null)
  const [{ nodes, edges }, setCanvasGraph] = useState<CanvasGraphState>({
    nodes: [],
    edges: [],
  })
  const [reactFlowInstance, setReactFlowInstance] =
    useState<ReactFlowInstance | null>(null)
  const { setViewport, getNode, screenToFlowPosition } = useReactFlow()
  const { toast } = useToast()
  const { workspaceId, workflowId, isReadOnly } = useWorkflow()
  const { selectedNodeId, setSelectedNodeId } = useWorkflowBuilder()
  const { resolvedTheme } = useTheme()
  const backgroundPatternColor =
    resolvedTheme === "dark" ? "#3f3f46" : "#91919a"
  const { data: graphData } = useGraph(workspaceId, workflowId ?? "")
  const { applyGraphOperations, refetchGraph } = useGraphOperations(
    workspaceId,
    workflowId ?? ""
  )
  const canUpdateWorkflow = useScopeCheck("workflow:update")
  const lacksUpdateScope = canUpdateWorkflow === false
  // Read-only viewers can still arrange nodes in their own view; nothing is saved.
  const isLayoutLocalOnly = isReadOnly || lacksUpdateScope
  const [graphVersion, setGraphVersion] = useState<number>(1)
  const [hydratedWorkflowId, setHydratedWorkflowId] = useState<string | null>(
    null
  )
  const [silhouettePosition, setSilhouettePosition] =
    useState<XYPosition | null>(null)
  const [isConnecting, setIsConnecting] = useState(false)
  const [pendingDeleteNodes, setPendingDeleteNodes] = useState<
    NodeRemoveChange[]
  >([])
  const [showDeleteDialog, setShowDeleteDialog] = useState(false)
  const openContextMenuId = useRef<string | null>(null)

  const setNodes = useCallback((value: SetStateAction<Node[]>) => {
    setCanvasGraph((current) => ({
      ...current,
      nodes: resolveStateAction(value, current.nodes),
    }))
  }, [])

  const setEdges = useCallback((value: SetStateAction<Edge[]>) => {
    setCanvasGraph((current) => ({
      ...current,
      edges: resolveStateAction(value, current.edges),
    }))
  }, [])

  const onNodesChange = useCallback(
    (changes: NodeChange[]) => {
      setNodes((currentNodes) => applyNodeChanges(changes, currentNodes))
    },
    [setNodes]
  )

  const onEdgesChange = useCallback(
    (changes: EdgeChange[]) => {
      setEdges((currentEdges) => applyEdgeChanges(changes, currentEdges))
    },
    [setEdges]
  )

  /**
   * Convert graph response to React Flow nodes and edges.
   */
  const buildNodesAndEdgesFromGraph = useCallback(
    (graph: GraphResponse): { nodes: Node[]; edges: Edge[] } => {
      const rfNodes: Node[] = graph.nodes.map((node) => {
        const nodeData = node as {
          id: string
          type: string
          position?: { x: number; y: number }
          data?: Record<string, unknown>
        }
        return {
          id: nodeData.id,
          type: nodeData.type === "trigger" ? TriggerTypename : "udf",
          position: nodeData.position ?? { x: 0, y: 0 },
          data: nodeData.data ?? {},
        } as Node
      })

      const rfEdges: Edge[] = graph.edges.map((edge) => {
        const edgeData = edge as {
          id?: string
          source: string
          target: string
          sourceHandle?: string
          label?: string
        }
        return {
          id:
            edgeData.id ??
            `reactflow__edge-${edgeData.source}-${edgeData.target}`,
          source: edgeData.source,
          target: edgeData.target,
          sourceHandle: edgeData.sourceHandle ?? undefined,
          label: edgeData.label === "Trigger" ? undefined : edgeData.label,
        }
      })

      return { nodes: rfNodes, edges: rfEdges }
    },
    []
  )

  const hydrateCanvasFromGraph = useCallback(
    (graphNodes: Node[], graphEdges: Edge[]) => {
      setCanvasGraph((current) => {
        const nextNodes = mergeHydratedNodes(current.nodes, graphNodes, {
          preserveEphemeral: true,
          isEphemeralNode: isEphemeral,
        })
        const nextEdges = mergeHydratedEdges(
          current.edges,
          graphEdges,
          nextNodes,
          {
            preserveEphemeral: true,
            isEphemeralNode: isEphemeral,
          }
        )

        return { nodes: nextNodes, edges: nextEdges }
      })
    },
    []
  )

  /**
   * Update canvas state from graph response (used after graph operations).
   */
  const updateStateFromGraph = useCallback(
    (graph: GraphResponse) => {
      setGraphVersion(graph.version)
      const { nodes: rfNodes, edges: rfEdges } =
        buildNodesAndEdgesFromGraph(graph)
      hydrateCanvasFromGraph(rfNodes, rfEdges)
      setHydratedWorkflowId(workflowId ?? null)
    },
    [buildNodesAndEdgesFromGraph, hydrateCanvasFromGraph, workflowId]
  )

  useEffect(() => {
    setHydratedWorkflowId(null)
    setCanvasGraph(removeEphemeralGraphElements)
    openContextMenuId.current = null
  }, [workflowId])

  /**
   * Load graph data when it becomes available.
   */
  useEffect(() => {
    if (!graphData || !reactFlowInstance) {
      return
    }

    try {
      // Build nodes and edges from graph API response
      const { nodes: graphNodes, edges: graphEdges } =
        buildNodesAndEdgesFromGraph(graphData)
      hydrateCanvasFromGraph(graphNodes, graphEdges)
      setGraphVersion(graphData.version)

      // Set viewport from graph if available
      const viewport = graphData.viewport as
        | { x?: number; y?: number; zoom?: number }
        | undefined
      setViewport({
        x: viewport?.x ?? 0,
        y: viewport?.y ?? 0,
        zoom: viewport?.zoom ?? 1,
      })
      setHydratedWorkflowId(workflowId ?? null)
    } catch (error) {
      console.error("Failed to initialize workflow graph:", error)
    }
  }, [
    graphData,
    reactFlowInstance,
    workflowId,
    buildNodesAndEdgesFromGraph,
    hydrateCanvasFromGraph,
    setViewport,
  ])

  // Keep node selection in sync with builder selection state without
  // re-running full graph hydration logic.
  useEffect(() => {
    // Avoid reconciling selection against stale nodes while switching workflows.
    if (!workflowId || hydratedWorkflowId !== workflowId) {
      return
    }

    if (nodes.length === 0) {
      return
    }

    // If a persisted selection points to a missing node, clear it so we
    // don't keep restoring a stale "not found" state.
    if (selectedNodeId && !nodes.some((node) => node.id === selectedNodeId)) {
      setSelectedNodeId(null)
      return
    }

    setNodes((currentNodes) => {
      let changed = false
      const nextNodes = currentNodes.map((node) => {
        const shouldBeSelected =
          selectedNodeId !== null && node.id === selectedNodeId
        if (node.selected === shouldBeSelected) {
          return node
        }
        changed = true
        return { ...node, selected: shouldBeSelected }
      })
      return changed ? nextNodes : currentNodes
    })
  }, [
    hydratedWorkflowId,
    nodes,
    selectedNodeId,
    setNodes,
    setSelectedNodeId,
    workflowId,
  ])

  const onPaneClick = useCallback(() => {
    setSelectedNodeId(null)
  }, [setSelectedNodeId])

  // Connections
  const onConnect = useCallback(
    async (params: Edge | Connection) => {
      console.log("Edge connected:", params)

      if (isReadOnly) return
      const targetId = params.target
      const sourceId = params.source
      if (!targetId || !sourceId) return

      // Use graph operations for all edges (trigger and action)
      const isTrigger = sourceId.startsWith("trigger")
      try {
        const operation: GraphOperation = {
          type: "add_edge",
          payload: {
            source_id: sourceId,
            source_type: isTrigger ? "trigger" : "udf",
            target_id: targetId,
            source_handle: isTrigger
              ? undefined
              : ((params.sourceHandle as "success" | "error") ?? "success"),
          },
        }

        const result = await applyGraphOperations({
          baseVersion: graphVersion,
          operations: [operation],
        })

        // Update state from the response
        updateStateFromGraph(result)
      } catch (error) {
        // Handle 409 conflict by refetching and retrying
        const apiError = error as { status?: number }
        if (apiError.status === 409) {
          console.log("Version conflict, refetching graph...")
          const latestGraph = await refetchGraph()
          setGraphVersion(latestGraph.version)
          // Retry with the latest version
          const operation: GraphOperation = {
            type: "add_edge",
            payload: {
              source_id: sourceId,
              source_type: isTrigger ? "trigger" : "udf",
              target_id: targetId,
              source_handle: isTrigger
                ? undefined
                : ((params.sourceHandle as "success" | "error") ?? "success"),
            },
          }
          const result = await applyGraphOperations({
            baseVersion: latestGraph.version,
            operations: [operation],
          })
          updateStateFromGraph(result)
        } else {
          console.error("Failed to add edge:", error)
          toast({
            title: "Failed to connect nodes",
            description: "Could not create the connection. Please try again.",
          })
        }
      }
    },
    [
      isReadOnly,
      graphVersion,
      applyGraphOperations,
      updateStateFromGraph,
      refetchGraph,
      toast,
    ]
  )

  const onConnectStart = useCallback(
    (event: MouseEvent | TouchEvent, params: OnConnectStartParams) => {
      connectingNodeId.current = params.nodeId
      connectingHandleId.current = params.handleId
      setIsConnecting(true)
    },
    []
  )

  const dropSelectorNode = useCallback(
    (event: MouseEvent | TouchEvent) => {
      const x = (event as MouseEvent).clientX - defaultNodeWidth / 2
      const y = (event as MouseEvent).clientY - defaultNodeHeight / 2
      const id = getId()
      const newNode: SelectorNodeType = {
        id,
        type: SelectorTypename,
        position: screenToFlowPosition({ x, y }),
        data: { type: "selector" },
        origin: [0.5, 0.0],
      }
      const prevContextMenuId = openContextMenuId.current
      setNodes((nds) =>
        nds.concat(newNode).filter((n) => n.id !== prevContextMenuId)
      )
      openContextMenuId.current = id
      return newNode
    },
    [screenToFlowPosition]
  ) // eslint-disable-line react-hooks/exhaustive-deps

  const onConnectEnd = useCallback(
    (event: MouseEvent | TouchEvent) => {
      event.preventDefault()
      event.stopPropagation()
      try {
        if (!connectingNodeId.current) return

        const targetIsPane = (event?.target as HTMLElement)?.classList.contains(
          "react-flow__pane"
        )

        if (targetIsPane) {
          const newNode = dropSelectorNode(event)
          const id = newNode.id

          const edge = {
            id,
            source: connectingNodeId.current,
            target: id,
            ...(connectingHandleId.current && {
              sourceHandle: connectingHandleId.current,
            }),
          } as Edge
          setEdges((eds) => [...eds, edge])
        }
      } finally {
        console.log("Cleaning up connect end")
        connectingHandleId.current = null
        setSilhouettePosition(null)
        setIsConnecting(false)
      }
    },
    [screenToFlowPosition] // eslint-disable-line react-hooks/exhaustive-deps
  )

  const onPaneMouseMove = useCallback(
    (event: React.MouseEvent) => {
      if (!isConnecting || !containerRef.current) return

      const bounds = containerRef.current.getBoundingClientRect()
      const x = event.clientX - bounds.left
      const y = event.clientY - bounds.top

      setSilhouettePosition({ x, y })
    },
    [isConnecting]
  )

  // Drag and drop
  const onDragOver = useCallback((event: React.DragEvent) => {
    event.preventDefault()
    event.dataTransfer.dropEffect = "move"
  }, [])

  useEffect(() => {
    setShowDeleteDialog(pendingDeleteNodes.length > 0)
  }, [pendingDeleteNodes])

  // Handle confirmed deletion
  const handleConfirmedDeletion = useCallback(async () => {
    if (!workflowId) return
    console.log("HANDLE CONFIRMED DELETION", {
      pendingDeleteNodes,
    })

    try {
      const deleteOperations: GraphOperation[] = pendingDeleteNodes.map(
        (node) => ({
          type: "delete_node",
          payload: { action_id: node.id },
        })
      )

      const result = await applyGraphOperations({
        baseVersion: graphVersion,
        operations: deleteOperations,
      })

      updateStateFromGraph(result)
      console.log("Actions deleted successfully")
    } catch (error) {
      const apiError = error as { status?: number }
      if (apiError.status === 409) {
        console.log("Version conflict on delete, refetching and retrying...")
        try {
          const latestGraph = await refetchGraph()
          const deleteOperations: GraphOperation[] = pendingDeleteNodes.map(
            (node) => ({
              type: "delete_node",
              payload: { action_id: node.id },
            })
          )
          const retryResult = await applyGraphOperations({
            baseVersion: latestGraph.version,
            operations: deleteOperations,
          })
          updateStateFromGraph(retryResult)
        } catch (retryError) {
          console.error("Failed to delete nodes after retry:", retryError)
        }
      } else {
        console.error("An error occurred while deleting Action nodes:", error)
        toast({
          title: "Failed to delete nodes",
          description:
            "Could not delete nodes. Please check the console logs for more information.",
        })
      }
    } finally {
      setShowDeleteDialog(false)
      setPendingDeleteNodes([])
    }
  }, [
    pendingDeleteNodes,
    workflowId,
    workspaceId,
    toast,
    applyGraphOperations,
    graphVersion,
    updateStateFromGraph,
    refetchGraph,
  ])

  const handleEdgesChange = useCallback(
    async (changes: EdgeChange[]) => {
      const edgesToRemove: Edge[] = []
      const nextChanges = changes.reduce((acc, change) => {
        if (change.type === "remove") {
          const edge = reactFlowInstance?.getEdge(change.id)
          if (!edge) {
            console.warn("Couldn't load edge, skipping")
            return acc
          }
          // Only delete the edge if it was selected
          if (edge.selected) {
            edgesToRemove.push(edge)
            return [...acc, change]
          }
          // Intercept the edge removal
          return acc
        }
        return [...acc, change]
      }, [] as EdgeChange[])

      // Persist edge deletions to backend via graph operations
      const deleteOperations: GraphOperation[] = edgesToRemove.map((edge) => {
        const isTrigger = edge.source.startsWith("trigger")
        return {
          type: "delete_edge" as const,
          payload: {
            source_id: edge.source,
            source_type: isTrigger ? "trigger" : "udf",
            target_id: edge.target,
            source_handle: isTrigger
              ? undefined
              : ((edge.sourceHandle as "success" | "error") ?? "success"),
          },
        }
      })

      if (deleteOperations.length > 0) {
        try {
          const result = await applyGraphOperations({
            baseVersion: graphVersion,
            operations: deleteOperations,
          })
          updateStateFromGraph(result)
        } catch (error) {
          const apiError = error as { status?: number }
          if (apiError.status === 409) {
            console.log(
              "Version conflict on edge deletion, refetching and retrying..."
            )
            try {
              const latestGraph = await refetchGraph()
              // Retry with the latest version
              const retryResult = await applyGraphOperations({
                baseVersion: latestGraph.version,
                operations: deleteOperations,
              })
              updateStateFromGraph(retryResult)
            } catch (retryError) {
              console.error("Failed to delete edges after retry:", retryError)
            }
          } else {
            console.error("Failed to persist edge deletion:", error)
          }
        }
      } else {
        // Just apply local changes for non-persistent changes
        onEdgesChange(nextChanges)
      }
    },
    [
      reactFlowInstance,
      onEdgesChange,
      graphVersion,
      applyGraphOperations,
      updateStateFromGraph,
      refetchGraph,
    ]
  )
  const handleNodesChange = useCallback(
    (changes: NodeChange[]) => {
      const pendingDeletes: NodeRemoveChange[] = []
      const nextChanges = changes.reduce((acc, change) => {
        // if this change is supposed to remove a node we want to validate it first
        if (change.type === "remove") {
          const node = getNode(change.id)
          if (!node) {
            console.warn("Couldn't load node, skipping")
            return acc
          }

          if (isInvincible(node)) {
            // Node is invincible, skip deletion
            return acc
          }
          if (isEphemeral(node)) {
            // Node is ephemeral, apply deletion
            return [...acc, change]
          }
          // All other nodes should be deleted
          pendingDeletes.push(change)
          return acc
        }

        // all other change types are just put into the next changes array
        return [...acc, change]
      }, [] as NodeChange[])

      if (pendingDeletes.length > 0) {
        console.log("Pending delete nodes:", pendingDeletes)
        setPendingDeleteNodes(pendingDeletes)
      }
      // apply the changes we kept
      onNodesChange(nextChanges)
    },
    [getNode, onNodesChange]
  )

  /**
   * Save node positions using graph operations.
   */
  const saveNodePositions = useCallback(
    async (nodesToSave: Node[]) => {
      const triggerNode = nodesToSave.find((n) => n.type === "trigger")
      const actionNodes = nodesToSave.filter(
        (n) => n.type === "udf" && !isEphemeral(n)
      )

      const operations: GraphOperation[] = []

      // Add move_nodes operation for action nodes
      if (actionNodes.length > 0) {
        operations.push({
          type: "move_nodes",
          payload: {
            positions: actionNodes.map((node) => ({
              action_id: node.id,
              x: node.position.x,
              y: node.position.y,
            })),
          },
        })
      }

      // Add update_trigger_position operation
      if (triggerNode) {
        operations.push({
          type: "update_trigger_position",
          payload: {
            x: triggerNode.position.x,
            y: triggerNode.position.y,
          },
        })
      }

      if (operations.length === 0 || isLayoutLocalOnly) return

      try {
        const result = await applyGraphOperations({
          baseVersion: graphVersion,
          operations,
        })
        // Only update version, not the full state (positions are already correct locally)
        setGraphVersion(result.version)
      } catch (error) {
        const apiError = error as { status?: number }
        if (apiError.status === 409) {
          console.log(
            "Version conflict on position save, refetching graph and retrying..."
          )
          try {
            const latestGraph = await refetchGraph()
            // Retry with the latest version
            const retryResult = await applyGraphOperations({
              baseVersion: latestGraph.version,
              operations,
            })
            setGraphVersion(retryResult.version)
          } catch (retryError) {
            console.error("Failed to save positions after retry:", retryError)
          }
        } else {
          console.error("Failed to save positions:", error)
        }
      }
    },
    [graphVersion, applyGraphOperations, refetchGraph, isLayoutLocalOnly]
  )

  const onLayout = useCallback(async () => {
    if (!workflowId) return
    if (isLayoutLocalOnly) {
      try {
        const preview = await graphPreviewAutoLayout({
          workspaceId,
          workflowId,
        })
        const { nodes: previewNodes, edges: previewEdges } =
          buildNodesAndEdgesFromGraph(preview)
        hydrateCanvasFromGraph(previewNodes, previewEdges)
      } catch (error) {
        console.error("Failed to preview auto-layout:", error)
        toast({
          title: "Failed to auto-layout workflow",
          description: "Please try again.",
        })
      }
      return
    }
    const operations: GraphOperation[] = [{ type: "auto_layout", payload: {} }]
    try {
      const result = await applyGraphOperations({
        baseVersion: graphVersion,
        operations,
      })
      updateStateFromGraph(result)
    } catch (error) {
      const apiError = error as { status?: number }
      if (apiError.status !== 409) {
        console.error("Failed to auto-layout workflow:", error)
        return
      }
      try {
        const latestGraph = await refetchGraph()
        const retryResult = await applyGraphOperations({
          baseVersion: latestGraph.version,
          operations,
        })
        updateStateFromGraph(retryResult)
      } catch (retryError) {
        console.error("Failed to auto-layout workflow after retry:", retryError)
      }
    }
  }, [
    workflowId,
    workspaceId,
    isLayoutLocalOnly,
    graphVersion,
    applyGraphOperations,
    refetchGraph,
    updateStateFromGraph,
    hydrateCanvasFromGraph,
    buildNodesAndEdgesFromGraph,
    toast,
  ])

  // Batch update positions when nodes are dragged
  const onNodesDragStop = useCallback(() => {
    if (!workflowId || !reactFlowInstance) return

    const currentNodes = reactFlowInstance.getNodes()
    saveNodePositions(currentNodes)
  }, [workflowId, reactFlowInstance, saveNodePositions])

  // Save viewport when panning/zooming stops
  const onMoveEnd = useCallback(
    async (_event: unknown, viewport: Viewport) => {
      if (!workflowId || lacksUpdateScope) return

      const operation: GraphOperation = {
        type: "update_viewport",
        payload: {
          x: viewport.x,
          y: viewport.y,
          zoom: viewport.zoom,
        },
      }

      try {
        const result = await applyGraphOperations({
          baseVersion: graphVersion,
          operations: [operation],
        })
        // Only update version (viewport is already correct locally)
        setGraphVersion(result.version)
      } catch (error) {
        const apiError = error as { status?: number }
        if (apiError.status === 409) {
          console.log(
            "Version conflict on viewport save, refetching and retrying..."
          )
          try {
            const latestGraph = await refetchGraph()
            // Retry with the latest version
            const retryResult = await applyGraphOperations({
              baseVersion: latestGraph.version,
              operations: [operation],
            })
            setGraphVersion(retryResult.version)
          } catch (retryError) {
            console.error("Failed to save viewport after retry:", retryError)
          }
        } else {
          console.error("Failed to save viewport:", error)
        }
      }
    },
    [
      workflowId,
      lacksUpdateScope,
      graphVersion,
      applyGraphOperations,
      refetchGraph,
    ]
  )

  // Add this function to center on a node
  const centerOnNode = useCallback(
    (nodeId: string) => {
      if (!reactFlowInstance) return

      const node = reactFlowInstance.getNode(nodeId)
      console.log("center on node", node)
      if (!node) return

      // Get the node's position and dimensions
      const x = node.position.x + (node.width ?? defaultNodeWidth) / 2
      const y = node.position.y + (node.height ?? defaultNodeHeight) / 2

      // Animate to the node's center position
      reactFlowInstance.setCenter(x, y, { duration: 800 })
    },
    [reactFlowInstance]
  )

  // Export the centerOnNode function through useImperativeHandle
  useImperativeHandle(
    ref,
    () => ({
      centerOnNode,
    }),
    [centerOnNode]
  )

  // Right click context menu
  const onPaneContextMenu = useCallback(
    (event: React.MouseEvent | MouseEvent) => {
      event.preventDefault()
      if (!reactFlowInstance) return
      // For React.MouseEvent, use nativeEvent, for MouseEvent use the event directly
      const nativeEvent = "nativeEvent" in event ? event.nativeEvent : event
      dropSelectorNode(nativeEvent)
    },
    [reactFlowInstance] // eslint-disable-line react-hooks/exhaustive-deps
  )

  // Handle adding action from toolbar
  const handleToolbarAddActions = useCallback(
    async (actions: RegistryActionReadMinimal[]) => {
      if (!workflowId || !reactFlowInstance || actions.length === 0) return

      // Get the center of the current viewport in screen coordinates
      const containerBounds = containerRef.current?.getBoundingClientRect()
      if (!containerBounds) return

      // screenToFlowPosition expects actual screen coordinates (clientX/clientY)
      // so we need to add the container's position to get the center in screen space
      const screenCenterX = containerBounds.left + containerBounds.width / 2
      const screenCenterY = containerBounds.top + containerBounds.height / 2

      // Convert screen position to flow position
      const position = screenToFlowPosition({
        x: screenCenterX,
        y: screenCenterY,
      })

      // Stack several nodes vertically so they don't overlap.
      const addNodeOps: GraphOperation[] = actions.map((action, i) => ({
        type: "add_node",
        payload: {
          type: action.action,
          title: action.default_title ?? action.action,
          position_x: position.x,
          position_y: position.y + i * NODE_STACK_OFFSET,
        },
      }))

      try {
        const result = await applyGraphOperations({
          baseVersion: graphVersion,
          operations: addNodeOps,
        })

        updateStateFromGraph(result)
        toast({
          title: actions.length === 1 ? "Action added" : "Actions added",
          description:
            actions.length === 1
              ? `Added "${actions[0].default_title ?? actions[0].action}" to the workflow.`
              : `Added ${actions.length} actions to the workflow.`,
        })
      } catch (error) {
        const apiError = error as { status?: number }
        if (apiError.status === 409) {
          try {
            const latestGraph = await refetchGraph()
            const result = await applyGraphOperations({
              baseVersion: latestGraph.version,
              operations: addNodeOps,
            })
            updateStateFromGraph(result)
          } catch (retryError) {
            console.error("Failed to add action after retry:", retryError)
            toast({
              title: "Failed to add action",
              description: "Could not add action. Please try again.",
            })
          }
        } else {
          console.error("Failed to add action:", error)
          toast({
            title: "Failed to add action",
            description: "Could not add action. Please try again.",
          })
        }
      }
    },
    [
      workflowId,
      reactFlowInstance,
      screenToFlowPosition,
      graphVersion,
      applyGraphOperations,
      updateStateFromGraph,
      refetchGraph,
      toast,
    ]
  )

  const handleToolbarAddAction = useCallback(
    (action: RegistryActionReadMinimal) => handleToolbarAddActions([action]),
    [handleToolbarAddActions]
  )

  return (
    <div ref={containerRef} style={{ height: "100%", width: "100%" }}>
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onConnect={onConnect}
        onConnectStart={onConnectStart}
        onConnectEnd={onConnectEnd}
        onPaneMouseMove={onPaneMouseMove}
        onDragOver={onDragOver}
        onInit={setReactFlowInstance}
        onNodesChange={handleNodesChange}
        onEdgesChange={handleEdgesChange}
        onNodeDragStop={onNodesDragStop}
        nodesConnectable={!isReadOnly}
        edgesReconnectable={!isReadOnly}
        // Managed workflows cannot write the graph, viewport included.
        onMoveEnd={isReadOnly ? undefined : onMoveEnd}
        onPaneClick={onPaneClick}
        defaultEdgeOptions={defaultEdgeOptions}
        nodeTypes={nodeTypes}
        proOptions={{ hideAttribution: true }}
        deleteKeyCode={isReadOnly ? null : ["Backspace", "Delete"]}
        fitView
        fitViewOptions={activeFitViewOptions}
        nodeDragThreshold={4}
        maxZoom={1}
        minZoom={0.25}
        panOnScroll
        connectionLineType={ConnectionLineType.SmoothStep}
        onPaneContextMenu={isReadOnly ? undefined : onPaneContextMenu}
      >
        <Background
          bgColor="hsl(var(--background))"
          color={backgroundPatternColor}
        />
        <Controls
          className="rounded-sm"
          fitViewOptions={activeFitViewOptions}
        />
        <Panel position="bottom-right" className="flex items-center gap-1">
          <Badge
            variant="outline"
            className="select-none bg-background text-xs font-normal hover:cursor-default"
          >
            Layout
          </Badge>
          <Button
            variant="outline"
            className="m-0 size-6 p-0 text-xs"
            onClick={onLayout}
          >
            <MoveVerticalIcon className="size-3" strokeWidth={2} />
          </Button>
        </Panel>
        <Panel position="bottom-center" className="mb-4">
          {isReadOnly ? (
            <ToggleConditionsButton />
          ) : (
            <CanvasToolbar
              onAddAction={handleToolbarAddAction}
              onAddActions={handleToolbarAddActions}
              embedded={embedded}
              trailing={<ToggleConditionsButton />}
            />
          )}
        </Panel>
        <NodeSilhouette
          position={silhouettePosition}
          isConnecting={isConnecting}
        />
        <DeleteActionNodeDialog
          open={showDeleteDialog}
          onOpenChange={(open) => {
            if (!open) {
              setPendingDeleteNodes([])
            }
          }}
          onConfirm={handleConfirmedDeletion}
        />
      </ReactFlow>
    </div>
  )
})

WorkflowCanvas.displayName = "WorkflowCanvas"

function NodeSilhouette({
  position,
  isConnecting,
}: {
  position: XYPosition | null
  isConnecting: boolean
}) {
  return (
    isConnecting &&
    position && (
      <div
        className="pointer-events-none absolute flex min-h-24 min-w-72 items-center justify-center rounded-md border border-emerald-500 bg-emerald-500/30 opacity-50"
        style={{
          left: position.x,
          top: position.y,
          transform: "translate(-50%, 20%)",
        }}
      >
        <PlusIcon className="size-6 text-muted-foreground/70" />
      </div>
    )
  )
}
