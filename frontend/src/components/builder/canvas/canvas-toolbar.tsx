import type { LucideIcon } from "lucide-react"
import {
  BlocksIcon,
  BoxIcon,
  DatabaseIcon,
  GitBranch,
  LayersIcon,
  MousePointerClickIcon,
  PlusIcon,
  SparklesIcon,
  SquareFunctionIcon,
  Table2Icon,
  WorkflowIcon,
} from "lucide-react"
import type { ReactNode } from "react"
import { useCallback, useEffect, useMemo, useState } from "react"
import type { RegistryActionReadMinimal } from "@/client"
import { getIcon } from "@/components/icons"
import { LockedFeatureModal } from "@/components/locked-feature-modal"
import {
  ActionListbox,
  type ActionSearchResult,
} from "@/components/registry/action-listbox"
import { ToolPickerDialog } from "@/components/tools/tool-picker-dialog"
import { Button } from "@/components/ui/button"
import { Kbd } from "@/components/ui/kbd"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  TOGGLE_CONDITIONS_SHORTCUT,
  useRunIfDisplay,
} from "@/hooks/use-run-if-display"
import {
  buildToolIndex,
  type ToolSelectionValue,
} from "@/lib/agent-preset-tools"
import { useBuilderRegistryActions } from "@/lib/hooks"
import { parseShortcutKeys } from "@/lib/tiptap-utils"
import { cn } from "@/lib/utils"

interface ActionCategory {
  id: string
  label: string
  namespace: string
  icon: LucideIcon
  /** Dropdown alignment - "start" aligns left, "center" centers, "end" aligns right */
  align?: "start" | "center" | "end"
}

const ACTION_CATEGORIES: ActionCategory[] = [
  {
    id: "core",
    label: "Core",
    namespace: "core",
    icon: BoxIcon,
    align: "center",
  },
  {
    id: "ai",
    label: "AI",
    namespace: "ai",
    icon: SparklesIcon,
    align: "center",
  },
  {
    id: "agent",
    label: "Agent",
    namespace: "ai",
    icon: MousePointerClickIcon,
    align: "center",
  },
  {
    id: "core.workflow",
    label: "Workflow",
    namespace: "core.workflow",
    icon: WorkflowIcon,
    align: "center",
  },
  {
    id: "core.transform",
    label: "Transform",
    namespace: "core.transform",
    icon: SquareFunctionIcon,
    align: "center",
  },
  {
    id: "core.cases",
    label: "Cases",
    namespace: "core.cases",
    icon: LayersIcon,
    align: "center",
  },
  {
    id: "core.table",
    label: "Tables",
    namespace: "core.table",
    icon: Table2Icon,
    align: "center",
  },
  {
    id: "core.sql",
    label: "SQL",
    namespace: "core.sql",
    icon: DatabaseIcon,
    align: "center",
  },
  {
    id: "tools",
    label: "Tools",
    namespace: "tools",
    icon: BlocksIcon,
    align: "center",
  },
]

// Custom sort orders for specific namespaces
const CORE_TOP = [
  "core.transform.reshape",
  "core.script.run_python",
  "core.http_request",
  "core.http_paginate",
  "core.http_poll",
  "core.ssh.execute_command",
  "core.send_email_smtp",
  "core.notifications.send",
  "core.grpc.request",
]
const WORKFLOW_TOP = [
  "core.workflow.execute",
  "core.workflow.get_status",
  "core.loop.start",
  "core.loop.end",
  "core.transform.scatter",
  "core.transform.gather",
]
const TRANSFORM_TOP = [
  "core.transform.reshape",
  "core.transform.scatter",
  "core.transform.gather",
  "core.transform.deduplicate",
  "core.transform.is_duplicate",
  "core.transform.apply",
  "core.transform.map",
  "core.transform.filter",
  "core.transform.flatten_json",
  "core.transform.eval_jsonpaths",
  "core.transform.is_in",
  "core.transform.not_in",
]
const SQL_TOP = ["core.duckdb.execute_sql", "core.sql.execute_query"]
const AI_TOP = ["ai.action", "ai.ranker", "ai.slackbot"]
const AGENT_TOP = ["ai.agent", "ai.preset_agent"]
function isLockedAction(action: RegistryActionReadMinimal): boolean {
  return action.availability?.locked ?? false
}

const WORKFLOW_EXTRA_ACTIONS = new Set([
  "core.transform.scatter",
  "core.transform.gather",
])
const WORKFLOW_NAMESPACES = ["core.workflow", "core.loop"]
const SQL_NAMESPACES = ["core.sql", "core.duckdb"]
const CATEGORY_STYLES: Record<string, { buttonClass: string }> = {
  core: {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  ai: {
    buttonClass:
      "text-muted-foreground hover:bg-sky-50/70 hover:text-foreground data-[state=open]:bg-sky-50/70",
  },
  agent: {
    buttonClass:
      "text-muted-foreground hover:bg-emerald-50/70 hover:text-foreground data-[state=open]:bg-emerald-50/70",
  },
  "core.workflow": {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  "core.transform": {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  "core.cases": {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  "core.table": {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  "core.sql": {
    buttonClass:
      "text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent",
  },
  tools: {
    buttonClass:
      "text-muted-foreground hover:bg-orange-50/70 hover:text-foreground data-[state=open]:bg-orange-50/70",
  },
}

function matchesNamespace(
  actionNamespace: string | undefined,
  namespace: string
): boolean {
  return (
    actionNamespace === namespace ||
    actionNamespace?.startsWith(`${namespace}.`) === true
  )
}

function isCoreAction(action: RegistryActionReadMinimal): boolean {
  if (action.action === "core.transform.reshape") return true
  if (action.action === "core.require") return true
  if (action.action === "core.send_email_smtp") return true
  if (action.action === "core.notifications.send") return true
  if (action.action.startsWith("core.http_")) return true
  if (matchesNamespace(action.namespace, "core.script")) return true
  if (matchesNamespace(action.namespace, "core.grpc")) return true
  if (matchesNamespace(action.namespace, "core.ssh")) return true
  return false
}

function isAgentAction(action: RegistryActionReadMinimal): boolean {
  return (
    action.action.startsWith("ai.") &&
    action.action.toLowerCase().includes("agent")
  )
}

function isAiAction(action: RegistryActionReadMinimal): boolean {
  return matchesNamespace(action.namespace, "ai") && !isAgentAction(action)
}

function sortWithTop(
  actions: RegistryActionReadMinimal[],
  topActions: string[]
): RegistryActionReadMinimal[] {
  return [...actions].sort((a, b) => {
    const aTopIndex = topActions.indexOf(a.action)
    const bTopIndex = topActions.indexOf(b.action)
    const aIsTop = aTopIndex !== -1
    const bIsTop = bTopIndex !== -1

    if (aIsTop && bIsTop) return aTopIndex - bTopIndex
    if (aIsTop) return -1
    if (bIsTop) return 1
    return a.action.localeCompare(b.action)
  })
}

function sortActions(
  actions: RegistryActionReadMinimal[],
  categoryId: string
): RegistryActionReadMinimal[] {
  if (categoryId === "core") {
    return sortWithTop(actions, CORE_TOP)
  } else if (categoryId === "core.workflow") {
    return sortWithTop(actions, WORKFLOW_TOP)
  } else if (categoryId === "core.transform") {
    return sortWithTop(actions, TRANSFORM_TOP)
  } else if (categoryId === "core.sql") {
    return sortWithTop(actions, SQL_TOP)
  } else if (categoryId === "ai") {
    return sortWithTop(actions, AI_TOP)
  } else if (categoryId === "agent") {
    return sortWithTop(actions, AGENT_TOP)
  }

  return [...actions].sort((a, b) => a.action.localeCompare(b.action))
}

export interface CanvasToolbarProps {
  onAddAction: (action: RegistryActionReadMinimal) => void
  /** Adds several actions at once; defaults to calling `onAddAction` per action. */
  onAddActions?: (actions: RegistryActionReadMinimal[]) => void
  /**
   * When true, collapse the toolbar into a small pill that expands into the
   * full category bar on hover (used in the embedded workflow artifact).
   */
  embedded?: boolean
  /** Extra controls rendered after the action categories, behind a divider. */
  trailing?: ReactNode
}

export function CanvasToolbar({
  onAddAction,
  onAddActions,
  embedded = false,
  trailing,
}: CanvasToolbarProps) {
  const { registryActions, registryActionsIsLoading } =
    useBuilderRegistryActions({ includeLocked: true })
  const [hovered, setHovered] = useState(false)
  // Track open category popovers so the bar stays expanded while one is open,
  // even though the pointer has left the bar to reach the popover.
  const [openCount, setOpenCount] = useState(0)

  const handleCategoryOpenChange = useCallback((open: boolean) => {
    setOpenCount((count) => Math.max(0, count + (open ? 1 : -1)))
  }, [])

  const actionsByCategory = useMemo(() => {
    if (!registryActions) return new Map<string, RegistryActionReadMinimal[]>()

    const grouped = new Map<string, RegistryActionReadMinimal[]>()

    for (const category of ACTION_CATEGORIES) {
      const actions = registryActions.filter((action) => {
        if (category.id === "core") {
          return isCoreAction(action)
        }
        if (category.id === "ai") {
          return isAiAction(action)
        }
        if (category.id === "agent") {
          return isAgentAction(action)
        }
        if (category.id === "core.workflow") {
          return (
            WORKFLOW_NAMESPACES.some((namespace) =>
              matchesNamespace(action.namespace, namespace)
            ) || WORKFLOW_EXTRA_ACTIONS.has(action.action)
          )
        }
        if (category.id === "core.sql") {
          return SQL_NAMESPACES.some((namespace) =>
            matchesNamespace(action.namespace, namespace)
          )
        }
        // For "tools", match anything starting with "tools."
        if (category.namespace === "tools") {
          return action.namespace?.startsWith("tools.") ?? false
        }
        // For others, match the exact namespace or starts with namespace.
        return matchesNamespace(action.namespace, category.namespace)
      })
      grouped.set(category.id, sortActions(actions, category.id))
    }

    return grouped
  }, [registryActions])

  const bar = (
    <div
      className={cn(
        "flex items-center gap-1 rounded-lg border bg-background/95 p-1 backdrop-blur supports-[backdrop-filter]:bg-background/80",
        // Keep the standalone builder toolbar elevated; the embedded toolbar stays flat.
        !embedded && "shadow-lg"
      )}
    >
      {ACTION_CATEGORIES.map((category) => {
        const Icon = category.icon
        const actions = actionsByCategory.get(category.id) ?? []

        if (category.id === "tools") {
          return (
            <ToolbarToolPickerButton
              key={category.id}
              category={category}
              actions={actions}
              isLoading={registryActionsIsLoading}
              onAddActions={
                onAddActions ??
                ((selected) => {
                  for (const action of selected) onAddAction(action)
                })
              }
              onOpenChange={embedded ? handleCategoryOpenChange : undefined}
              Icon={Icon}
            />
          )
        }

        return (
          <ToolbarCategoryDropdown
            key={category.id}
            category={category}
            actions={actions}
            isLoading={registryActionsIsLoading}
            onAddAction={onAddAction}
            onOpenChange={embedded ? handleCategoryOpenChange : undefined}
            Icon={Icon}
          />
        )
      })}
      {trailing && (
        <>
          <div className="mx-0.5 h-5 w-px bg-border" />
          {trailing}
        </>
      )}
    </div>
  )

  if (!embedded) {
    return <TooltipProvider delayDuration={300}>{bar}</TooltipProvider>
  }

  // Expanded while hovered or while a category popover is open; otherwise the
  // bar collapses back into the pill once the pointer leaves.
  const expanded = hovered || openCount > 0

  return (
    <TooltipProvider delayDuration={300}>
      <div
        className="flex items-center justify-center"
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
      >
        {expanded ? (
          <div className="duration-150 animate-in fade-in-0 zoom-in-95">
            {bar}
          </div>
        ) : (
          <button
            type="button"
            aria-label="Show actions"
            onClick={() => setHovered(true)}
            className="flex items-center gap-1 rounded-full border bg-background/95 px-2 py-0.5 text-muted-foreground backdrop-blur transition-colors duration-150 animate-in fade-in-0 zoom-in-95 hover:text-foreground supports-[backdrop-filter]:bg-background/80"
          >
            <PlusIcon className="size-3" />
            <span className="flex items-center gap-0.5">
              <span className="size-0.5 rounded-full bg-muted-foreground/40" />
              <span className="size-0.5 rounded-full bg-muted-foreground/40" />
              <span className="size-0.5 rounded-full bg-muted-foreground/40" />
            </span>
          </button>
        )}
      </div>
    </TooltipProvider>
  )
}

interface ToolbarCategoryDropdownProps {
  category: ActionCategory
  actions: RegistryActionReadMinimal[]
  isLoading: boolean
  onAddAction: (action: RegistryActionReadMinimal) => void
  Icon: LucideIcon
  /** Notified whenever this category's popover opens or closes. */
  onOpenChange?: (open: boolean) => void
}

const EMPTY_TOOL_SELECTION: ToolSelectionValue = {
  actions: [],
  mcpIntegrations: [],
}

/** Opens the full tool picker dialog and adds every picked action on Done. */
function ToolbarToolPickerButton({
  category,
  actions,
  isLoading,
  onAddActions,
  Icon,
  onOpenChange,
}: Omit<ToolbarCategoryDropdownProps, "onAddAction"> & {
  onAddActions: (actions: RegistryActionReadMinimal[]) => void
}) {
  const [open, setOpen] = useState(false)
  const [lockedFeatureOpen, setLockedFeatureOpen] = useState(false)
  const categoryStyle = CATEGORY_STYLES[category.id]

  const index = useMemo(
    () => buildToolIndex(actions, [], { filterAgentTools: false }),
    [actions]
  )
  const actionsByKey = useMemo(
    () => new Map(actions.map((action) => [action.action, action])),
    [actions]
  )

  const setOpenAndNotify = useCallback(
    (next: boolean) => {
      setOpen(next)
      onOpenChange?.(next)
    },
    [onOpenChange]
  )

  const handleChange = useCallback(
    (value: ToolSelectionValue) => {
      const selected = value.actions.flatMap((key) => {
        const action = actionsByKey.get(key)
        return action ? [action] : []
      })
      if (selected.length > 0) onAddActions(selected)
    },
    [actionsByKey, onAddActions]
  )

  return (
    <>
      <LockedFeatureModal
        open={lockedFeatureOpen}
        onOpenChange={setLockedFeatureOpen}
      />
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            aria-label={category.label}
            aria-haspopup="dialog"
            data-state={open ? "open" : "closed"}
            className={cn("size-9", categoryStyle?.buttonClass)}
            disabled={isLoading || actions.length === 0}
            onClick={() => setOpenAndNotify(true)}
          >
            <Icon className="size-5" />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          {category.label}
        </TooltipContent>
      </Tooltip>
      <ToolPickerDialog
        index={index}
        open={open}
        onOpenChange={setOpenAndNotify}
        value={EMPTY_TOOL_SELECTION}
        onChange={handleChange}
        approvalsEnabled={false}
        mcpEnabled={false}
        onLockedSelect={() => setLockedFeatureOpen(true)}
      />
    </>
  )
}

/**
 * Toolbar toggle that shows or hides every `run_if` condition on the canvas,
 * also bound to the {@link TOGGLE_CONDITIONS_SHORTCUT} keyboard shortcut.
 */
export function ToggleConditionsButton() {
  const { showAll, toggleShowAll } = useRunIfDisplay()
  const shortcutKeys = useMemo(
    () => parseShortcutKeys({ shortcutKeys: TOGGLE_CONDITIONS_SHORTCUT }),
    []
  )
  const label = showAll ? "Hide all conditions" : "Show all conditions"

  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      if (!(event.metaKey || event.ctrlKey) || event.repeat) {
        return
      }
      if (event.key === ".") {
        event.preventDefault()
        toggleShowAll()
      }
    }

    window.addEventListener("keydown", handleKeyDown)
    return () => window.removeEventListener("keydown", handleKeyDown)
  }, [toggleShowAll])

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          aria-label={label}
          aria-pressed={showAll}
          className={cn(
            "size-9",
            showAll &&
              "bg-teal-500/15 text-teal-700 hover:bg-teal-500/25 dark:text-teal-300"
          )}
          onClick={toggleShowAll}
        >
          <GitBranch className="size-5" />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top" className="flex items-center gap-2 text-xs">
        <span>{label}</span>
        <span className="inline-flex items-center gap-1">
          {shortcutKeys.map((key) => (
            <Kbd key={key}>{key}</Kbd>
          ))}
        </span>
      </TooltipContent>
    </Tooltip>
  )
}

function ToolbarCategoryDropdown({
  category,
  actions,
  isLoading,
  onAddAction,
  Icon,
  onOpenChange,
}: ToolbarCategoryDropdownProps) {
  const [open, setOpen] = useState(false)
  const [lockedFeatureOpen, setLockedFeatureOpen] = useState(false)

  // Single funnel for open/close so the parent is notified for both user-driven
  // (Radix) and programmatic (select) transitions.
  const setOpenAndNotify = useCallback(
    (next: boolean) => {
      setOpen(next)
      onOpenChange?.(next)
    },
    [onOpenChange]
  )
  const categoryStyle = CATEGORY_STYLES[category.id]

  const results = useMemo<ActionSearchResult[]>(
    () => actions.map((action) => ({ action, matches: [] })),
    [actions]
  )

  const handleSelect = useCallback(
    (action: RegistryActionReadMinimal) => {
      if (isLockedAction(action)) {
        setOpenAndNotify(false)
        setLockedFeatureOpen(true)
        return
      }
      onAddAction(action)
      setOpenAndNotify(false)
    },
    [onAddAction, setOpenAndNotify]
  )

  function renderActionIcon(action: RegistryActionReadMinimal) {
    return getIcon(action.action, {
      className: "size-8 rounded-md border p-1.5",
    })
  }

  function renderActionItem({ action }: ActionSearchResult) {
    return (
      <div
        className={cn(
          "flex w-full items-center gap-3 py-2 text-xs",
          isLockedAction(action) && "text-muted-foreground"
        )}
      >
        {renderActionIcon(action)}
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-xs font-medium">
            {action.default_title ?? action.action}
          </span>
          <span className="truncate text-xs text-muted-foreground">
            {action.action}
          </span>
        </div>
      </div>
    )
  }

  return (
    <>
      <LockedFeatureModal
        open={lockedFeatureOpen}
        onOpenChange={setLockedFeatureOpen}
      />
      <Popover open={open} onOpenChange={setOpenAndNotify}>
        <Tooltip>
          <TooltipTrigger asChild>
            <PopoverTrigger asChild>
              <Button
                variant="ghost"
                size="icon"
                className={cn("size-9", categoryStyle?.buttonClass)}
                disabled={isLoading || actions.length === 0}
              >
                <Icon className="size-5" />
              </Button>
            </PopoverTrigger>
          </TooltipTrigger>
          <TooltipContent side="top" className="text-xs">
            {category.label}
          </TooltipContent>
        </Tooltip>
        <PopoverContent
          side="top"
          align={category.align ?? "start"}
          className="w-80 p-0"
          sideOffset={8}
        >
          <ActionListbox
            results={results}
            autoFocus
            heading={`${category.label} actions`}
            label={`${category.label} actions`}
            empty="No actions found"
            onSelect={handleSelect}
            renderItem={renderActionItem}
          />
        </PopoverContent>
      </Popover>
    </>
  )
}
