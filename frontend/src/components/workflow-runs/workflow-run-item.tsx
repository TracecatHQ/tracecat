"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { format, formatDistanceToNow } from "date-fns"
import {
  Check,
  CircleCheck,
  CircleDot,
  CircleHelpIcon,
  Clock3,
  FlagTriangleRight,
} from "lucide-react"
import Link from "next/link"
import { useRouter } from "next/navigation"
import { useState } from "react"
import type {
  TriggerType,
  WorkflowExecutionReadMinimal,
  WorkflowRunReadMinimal,
} from "@/client"
import { WorkflowExecutionStatusIcon } from "@/components/executions/nav"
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
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  RowMenu,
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
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Optional columns of a run row, in display order. */
export const RUN_COLUMN_IDS = [
  "alias",
  "trigger",
  "start_time",
  "close_time",
  "duration",
] as const
export type RunColumnId = (typeof RUN_COLUMN_IDS)[number]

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

function getRelativeDateLabel(dateValue: string): string {
  const timestamp = new Date(dateValue).getTime()
  if (Number.isNaN(timestamp)) {
    return "-"
  }
  return formatDistanceToNow(new Date(dateValue), { addSuffix: true })
}

export function WorkflowRunItem({
  run,
  checked,
  onCheckedChange,
  onCancel,
  onTerminate,
  onReset,
  columns = RUN_COLUMN_IDS,
}: WorkflowRunItemProps) {
  const durationLabel = getDurationLabel(run)
  const router = useRouter()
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

  const statusIcon = SUPPORTED_STATUS_ICONS.has(run.status) ? (
    <WorkflowExecutionStatusIcon status={run.status} className="size-4" />
  ) : (
    <CircleHelpIcon className="size-4 text-muted-foreground" />
  )
  const isRunning = run.status === "RUNNING"

  return (
    <RowMenuTarget>
      <div
        className={cn(
          "group/item flex w-full items-center gap-2 border-b border-border/50 py-2 pl-3 pr-3 text-left transition-colors",
          "hover:bg-muted/50",
          checked && "bg-muted/30",
          detailPath && "cursor-pointer"
        )}
        onClick={() => {
          if (detailPath) {
            router.push(detailPath)
          }
        }}
      >
        <button
          type="button"
          className="flex h-7 w-7 shrink-0 items-center justify-center"
          onClick={(event) => {
            event.stopPropagation()
            onCheckedChange(!checked)
          }}
          role="checkbox"
          aria-checked={checked}
          aria-label={`Select run ${run.id}`}
        >
          <span
            className={cn(
              "flex size-4 shrink-0 items-center justify-center rounded-sm border transition-colors",
              !checked && "opacity-0 group-hover/item:opacity-100",
              checked
                ? "border-primary bg-primary text-primary-foreground"
                : "border-muted-foreground/40 bg-transparent"
            )}
          >
            {checked && <Check className="size-3" aria-hidden />}
          </span>
        </button>

        <div className="flex min-w-0 flex-1 items-center gap-3">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            {statusIcon}
            {workflowId ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate text-xs font-medium">
                      {run.workflow_title ?? "Unknown workflow"}
                    </span>
                    {run.workflow_alias && columns.includes("alias") ? (
                      <span className="truncate text-[10px] text-muted-foreground">
                        @{run.workflow_alias}
                      </span>
                    ) : null}
                  </div>
                </TooltipTrigger>
                <TooltipContent>
                  <span>Workflow ID: {workflowId}</span>
                </TooltipContent>
              </Tooltip>
            ) : (
              <div className="flex min-w-0 items-center gap-2">
                <span className="truncate text-xs font-medium">
                  {run.workflow_title ?? "Unknown workflow"}
                </span>
                {run.workflow_alias && columns.includes("alias") ? (
                  <span className="truncate text-[10px] text-muted-foreground">
                    @{run.workflow_alias}
                  </span>
                ) : null}
              </div>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {columns.includes("trigger") && (
              <Badge
                variant="secondary"
                className="h-5 px-2 text-[10px] font-normal"
              >
                {TRIGGER_LABELS[run.trigger_type] ?? run.trigger_type}
              </Badge>
            )}
            {columns.includes("duration") && durationLabel && (
              <Badge
                variant="secondary"
                className="h-5 px-2 text-[10px] font-normal"
              >
                <Clock3 className="mr-1 size-3" />
                {durationLabel}
              </Badge>
            )}
            {columns.includes("start_time") && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Badge
                    variant="secondary"
                    className="h-5 cursor-default px-2 text-[10px] font-normal"
                  >
                    <FlagTriangleRight className="mr-1 size-3" />
                    {getRelativeDateLabel(run.start_time)}
                  </Badge>
                </TooltipTrigger>
                <TooltipContent>
                  Started {format(new Date(run.start_time), "PPpp")}
                </TooltipContent>
              </Tooltip>
            )}
            {!columns.includes("close_time") ? null : run.close_time ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Badge
                    variant="secondary"
                    className="h-5 cursor-default px-2 text-[10px] font-normal"
                  >
                    <CircleCheck className="mr-1 size-3" />
                    {getRelativeDateLabel(run.close_time)}
                  </Badge>
                </TooltipTrigger>
                <TooltipContent>
                  Ended {format(new Date(run.close_time), "PPpp")}
                </TooltipContent>
              </Tooltip>
            ) : (
              <Badge
                variant="secondary"
                className="h-5 px-2 text-[10px] font-normal"
              >
                <CircleDot className="mr-1 size-3" />
                Open
              </Badge>
            )}
          </div>
        </div>

        <RowMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost"
              className="size-7 p-0 text-muted-foreground opacity-0 transition-opacity group-hover/item:opacity-100 data-[state=open]:opacity-100"
              onClick={(event) => event.stopPropagation()}
            >
              <span className="sr-only">Open run actions</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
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
