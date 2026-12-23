"use client"

import { format } from "date-fns"
import { CircleHelpIcon } from "lucide-react"
import Link from "next/link"
import { type CSSProperties, useState } from "react"
import type {
  TriggerType,
  WorkflowExecutionReadMinimal,
  WorkflowRunReadMinimal,
} from "@/client"
import { getExecutionStatusIcon } from "@/components/executions/nav"
import { ListSelectionCheckbox } from "@/components/page-toolbar"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuSeparator,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { parseExecutionId } from "@/lib/event-history"
import { capitalizeFirst, cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Optional columns of a run row, in display order. */
export const RUN_COLUMN_IDS = [
  "alias",
  "trigger",
  "start_time",
  "close_time",
  "duration",
] as const
/** Identifier persisted in the Display picker and saved views. */
export type RunColumnId = (typeof RUN_COLUMN_IDS)[number]

const RUN_TABLE_COLUMNS = [
  { id: "trigger", label: "Trigger", width: 11 },
  { id: "duration", label: "Duration", width: 10 },
  { id: "start_time", label: "Started", width: 8 },
  { id: "close_time", label: "Ended", width: 8 },
] as const

const RUN_GRID_CLASS = "grid items-center gap-2 pl-[18px] pr-4"
const RUN_HEADER_FIRST_COLUMN_CLASS = "pl-[30px]"
const RUN_ROW_FIRST_COLUMN_CLASS = "pl-7"
const WORKFLOW_MIN_WIDTH_REM = 15.25
const ACTIONS_WIDTH_REM = 2
const HORIZONTAL_PADDING_REM = 1.875

function getVisibleRunColumns(columns: readonly RunColumnId[]) {
  return RUN_TABLE_COLUMNS.filter(({ id }) => columns.includes(id))
}

function runGridStyle(
  columns: ReturnType<typeof getVisibleRunColumns>
): CSSProperties {
  const fixedWidths = columns.map(({ width }) => width)
  const minWidth =
    WORKFLOW_MIN_WIDTH_REM +
    ACTIONS_WIDTH_REM +
    HORIZONTAL_PADDING_REM +
    fixedWidths.reduce((sum, width) => sum + width, 0) +
    (columns.length + 1) * 0.5
  return {
    gridTemplateColumns: [
      `minmax(${WORKFLOW_MIN_WIDTH_REM}rem,1fr)`,
      ...fixedWidths.map((width) => `${width}rem`),
      `${ACTIONS_WIDTH_REM}rem`,
    ].join(" "),
    minWidth: `${minWidth}rem`,
  }
}

/** Column labels for both workflow and response run lists. */
export function WorkflowRunsColumnHeader({
  columns,
}: {
  columns: readonly RunColumnId[]
}) {
  const visibleColumns = getVisibleRunColumns(columns)
  return (
    <div
      style={runGridStyle(visibleColumns)}
      className={cn(
        RUN_GRID_CLASS,
        "sticky top-0 z-20 h-9 border-b bg-background text-xs font-medium text-muted-foreground"
      )}
    >
      <span className={RUN_HEADER_FIRST_COLUMN_CLASS}>Workflow</span>
      {visibleColumns.map(({ id, label }) => (
        <span key={id}>{label}</span>
      ))}
    </div>
  )
}

/** Keep only known run columns, in display order. */
export function normalizeRunColumns(
  columns: readonly string[] | null | undefined
): RunColumnId[] {
  if (!columns) return [...RUN_COLUMN_IDS]
  return RUN_COLUMN_IDS.filter((column) => columns.includes(column))
}

/** Display labels for run trigger types. */
export const TRIGGER_LABELS: Partial<Record<TriggerType, string>> = {
  manual: "Manual",
  scheduled: "Schedule",
  webhook: "Webhook",
  case: "Case",
}

function getDurationLabel(run: WorkflowRunReadMinimal): string | null {
  if (!run.close_time) return null
  const seconds = Math.max(
    0,
    Math.round(
      (new Date(run.close_time).getTime() -
        new Date(run.start_time).getTime()) /
        1000
    )
  )
  if (Number.isNaN(seconds)) return null
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`
}

interface WorkflowRunItemProps {
  run: WorkflowRunReadMinimal
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  onCancel: (executionId: string) => void
  onTerminate: (executionId: string) => void
  onReset: (executionId: string) => void
  /** Optional columns to show. Defaults to all. */
  columns?: readonly RunColumnId[]
}

const SUPPORTED_STATUS_ICONS = new Set<WorkflowExecutionReadMinimal["status"]>([
  "RUNNING",
  "COMPLETED",
  "FAILED",
  "CANCELED",
  "TERMINATED",
  "CONTINUED_AS_NEW",
  "TIMED_OUT",
])

function TimestampCell({ value, label }: { value: string; label: string }) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return <span>—</span>
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span>
          {format(
            date,
            date.getFullYear() === new Date().getFullYear()
              ? "MMM d, HH:mm"
              : "MMM d, yyyy"
          )}
        </span>
      </TooltipTrigger>
      <TooltipContent>
        {label}: {date.toLocaleString()}
      </TooltipContent>
    </Tooltip>
  )
}

/** A workflow run link with independently actionable selection and menus. */
export function WorkflowRunItem({
  run,
  checked,
  onCheckedChange,
  onCancel,
  onTerminate,
  onReset,
  columns = RUN_COLUMN_IDS,
}: WorkflowRunItemProps) {
  const workspaceId = useWorkspaceId()
  const [terminateConfirmOpen, setTerminateConfirmOpen] = useState(false)
  let executionSuffix: string | null = null
  try {
    const parsed = parseExecutionId(run.id)
    executionSuffix = parsed[1]
  } catch {
    executionSuffix = null
  }
  const workflowId = run.workflow_id

  const detailPath =
    workflowId && executionSuffix
      ? `/workspaces/${workspaceId}/workflows/${workflowId}/executions/${executionSuffix}`
      : null
  const workflowPath = workflowId
    ? `/workspaces/${workspaceId}/workflows/${workflowId}`
    : null

  const statusLabel = capitalizeFirst(
    run.status.toLowerCase().replaceAll("_", " ")
  )
  const statusIcon = SUPPORTED_STATUS_ICONS.has(run.status) ? (
    <Tooltip>
      <TooltipTrigger asChild>
        <span role="img" aria-label={statusLabel} className="inline-flex">
          {getExecutionStatusIcon(run.status, "size-4")}
        </span>
      </TooltipTrigger>
      <TooltipContent>{statusLabel}</TooltipContent>
    </Tooltip>
  ) : (
    <CircleHelpIcon className="size-4 text-muted-foreground" />
  )
  const isRunning = run.status === "RUNNING"
  const visibleColumns = getVisibleRunColumns(columns)
  const gridStyle = runGridStyle(visibleColumns)
  const gridClass = cn(RUN_GRID_CLASS, "py-2 text-xs")
  const openLabel = isRunning ? "Open" : "—"

  const workflowTitle = (
    <span className="flex min-w-0 items-center gap-2">
      <span className="truncate">
        {run.workflow_title ?? "Unknown workflow"}
      </span>
      {run.workflow_alias && columns.includes("alias") && (
        <span className="max-w-[50%] shrink-0 truncate text-muted-foreground">
          @{run.workflow_alias}
        </span>
      )}
    </span>
  )
  const cells = {
    trigger:
      TRIGGER_LABELS[run.trigger_type] ??
      capitalizeFirst(run.trigger_type.replaceAll("_", " ")),
    duration: getDurationLabel(run) ?? "—",
    start_time: <TimestampCell value={run.start_time} label="Started" />,
    close_time: run.close_time ? (
      <TimestampCell value={run.close_time} label="Ended" />
    ) : (
      openLabel
    ),
  }
  const rowCells = (
    <>
      <div
        className={cn(
          "flex min-w-0 items-center gap-2",
          RUN_ROW_FIRST_COLUMN_CLASS
        )}
      >
        <span className="flex size-5 shrink-0 items-center justify-center">
          {statusIcon}
        </span>
        {workflowId ? (
          <Tooltip>
            <TooltipTrigger asChild>{workflowTitle}</TooltipTrigger>
            <TooltipContent>Workflow ID: {workflowId}</TooltipContent>
          </Tooltip>
        ) : (
          workflowTitle
        )}
      </div>
      {visibleColumns.map(({ id }) => (
        <span key={id} className="truncate text-muted-foreground">
          {cells[id]}
        </span>
      ))}
    </>
  )

  return (
    <RowMenuTarget>
      <div
        className={cn(
          "group/item relative border-b border-border/50 transition-colors",
          "hover:bg-muted/50",
          checked && "bg-muted hover:bg-muted"
        )}
        style={{ minWidth: gridStyle.minWidth }}
      >
        {detailPath ? (
          <Link href={detailPath} style={gridStyle} className={gridClass}>
            {rowCells}
          </Link>
        ) : (
          <div style={gridStyle} className={gridClass}>
            {rowCells}
          </div>
        )}
        <div className="pointer-events-none absolute inset-y-0 left-3 flex items-center">
          <ListSelectionCheckbox
            className={cn(
              "pointer-events-auto",
              !checked &&
                "opacity-0 group-hover/item:opacity-100 focus-visible:opacity-100"
            )}
            checked={checked}
            onCheckedChange={(next) => onCheckedChange(next === true)}
            aria-label={`Select run ${run.id}`}
          />
        </div>

        <RowMenu>
          <RowMenuButton
            label="Open run actions"
            className="absolute right-4 top-1/2 -translate-y-1/2 text-muted-foreground opacity-0 transition-opacity group-hover/item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100"
          />
          <RowMenuContent align="end">
            {workflowPath ? (
              <RowMenuItem asChild className="text-xs">
                <Link
                  href={workflowPath}
                  onClick={(event) => {
                    event.stopPropagation()
                  }}
                >
                  View workflow
                </Link>
              </RowMenuItem>
            ) : null}
            {isRunning ? (
              <RowMenuItem
                className="text-xs"
                onClick={(event) => {
                  event.stopPropagation()
                  onCancel(run.id)
                }}
              >
                Cancel
              </RowMenuItem>
            ) : null}
            {isRunning ? (
              <RowMenuItem
                className="text-xs text-rose-500 focus:text-rose-600"
                onClick={(event) => {
                  event.stopPropagation()
                  setTerminateConfirmOpen(true)
                }}
              >
                Terminate
              </RowMenuItem>
            ) : null}
            <RowMenuSeparator />
            <RowMenuItem
              className="text-xs"
              onClick={(event) => {
                event.stopPropagation()
                onReset(run.id)
              }}
            >
              Reset
            </RowMenuItem>
          </RowMenuContent>
        </RowMenu>

        <AlertDialog
          open={terminateConfirmOpen}
          onOpenChange={(nextOpen) => setTerminateConfirmOpen(nextOpen)}
        >
          <AlertDialogContent onClick={(event) => event.stopPropagation()}>
            <AlertDialogHeader>
              <AlertDialogTitle>Terminate workflow run</AlertDialogTitle>
              <AlertDialogDescription>
                This will immediately terminate the run. This action cannot be
                undone.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel
                onClick={(event) => {
                  event.stopPropagation()
                  setTerminateConfirmOpen(false)
                }}
              >
                Cancel
              </AlertDialogCancel>
              <AlertDialogAction
                variant="destructive"
                onClick={(event) => {
                  event.stopPropagation()
                  setTerminateConfirmOpen(false)
                  onTerminate(run.id)
                }}
              >
                Terminate
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </div>
    </RowMenuTarget>
  )
}
