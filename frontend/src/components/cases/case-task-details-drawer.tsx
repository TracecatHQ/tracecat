"use client"

import { formatDistanceToNow } from "date-fns"
import { CircleAlert, CircleCheck, Undo2, Workflow, Zap } from "lucide-react"
import Link from "next/link"
import { type ReactNode, useEffect, useRef, useState } from "react"
import type {
  CasePriority,
  CaseTaskRead,
  CaseTaskStatus,
  ResponseActionCallRead,
  ResponseActionRead,
  WorkflowRunReadMinimal,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CaseCommentViewer } from "@/components/cases/case-description-editor"
import type { CaseTaskAssigneeDisplay } from "@/components/cases/case-task-fields"
import { CaseTaskRunConfirmDialog } from "@/components/cases/case-task-run-confirm-dialog"
import {
  CASE_TASK_STATUSES,
  CaseTaskStatusIcon,
  priorityIconTone,
} from "@/components/cases/case-task-status"
import { CaseValueDrawer } from "@/components/cases/case-value-drawer"
import { WorkflowExecutionStatusIcon } from "@/components/executions/nav"
import { getIcon } from "@/components/icons"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { toast } from "@/components/ui/use-toast"
import UserAvatar from "@/components/user-avatar"
import {
  useCheckResponseActionRun,
  useRevertResponseActionRun,
} from "@/hooks/use-response-actions"
import { useCaseTaskWorkflowRuns } from "@/hooks/use-workflow-runs"
import { parseExecutionId } from "@/lib/event-history"
import { cn, undoSlugify } from "@/lib/utils"

/** Props for {@link CaseTaskDetailsDrawer}. */
export interface CaseTaskDetailsDrawerProps {
  task: CaseTaskRead
  /** Status, priority and assignee as the row shows them, pending edits included. */
  status: CaseTaskStatus
  priority: CasePriority
  assignee: CaseTaskAssigneeDisplay | null
  /** Response action the task runs, if any. */
  responseAction: ResponseActionRead | null
  /** Starts the task's response action. */
  onRun: () => void
  runPending: boolean
  workspaceId: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * A case task in full, in the case page's non-modal left drawer: its
 * description, properties, the response action it runs, the inputs that
 * action starts with, and every run started from the task, newest first.
 */
export function CaseTaskDetailsDrawer({
  task,
  status,
  priority,
  assignee,
  responseAction,
  onRun,
  runPending,
  workspaceId,
  open,
  onOpenChange,
}: CaseTaskDetailsDrawerProps) {
  return (
    <CaseValueDrawer
      open={open}
      onOpenChange={onOpenChange}
      title={task.title}
      description="Case task"
    >
      {open && (
        <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto p-4">
          <section className="flex flex-col gap-1.5">
            <SectionLabel>Description</SectionLabel>
            {task.description ? (
              <div className="min-w-0 text-sm leading-6">
                <CaseCommentViewer
                  content={task.description}
                  workspaceId={workspaceId}
                />
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">No description</p>
            )}
          </section>
          <TaskProperties
            task={task}
            status={status}
            priority={priority}
            assignee={assignee}
          />
          <ResponseActionSection
            responseAction={responseAction}
            onRun={onRun}
            runPending={runPending}
            taskId={task.id}
            workspaceId={workspaceId}
          />
          <InputsSection task={task} responseAction={responseAction} />
          <CaseTaskWorkflowRunsList
            taskId={task.id}
            workspaceId={workspaceId}
          />
        </div>
      )}
    </CaseValueDrawer>
  )
}

function SectionLabel({ children }: { children: ReactNode }) {
  return <span className="text-xs text-muted-foreground">{children}</span>
}

/** A bordered section with a title and an item count, one per group of rows. */
function DetailCard({
  title,
  count,
  children,
}: {
  title: string
  count?: number
  children: ReactNode
}) {
  return (
    <section className="overflow-hidden rounded-md border">
      <header className="flex items-center gap-2 border-b px-3 py-2">
        <h3 className="text-xs font-medium">{title}</h3>
        {count !== undefined && (
          <Badge
            variant="secondary"
            className="h-5 px-1.5 text-[10px] font-normal"
          >
            {count}
          </Badge>
        )}
      </header>
      {children}
    </section>
  )
}

function Property({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <SectionLabel>{label}</SectionLabel>
      <div className="flex min-w-0 items-center gap-1.5 text-xs">
        {children}
      </div>
    </div>
  )
}

function TaskProperties({
  task,
  status,
  priority,
  assignee,
}: Pick<
  CaseTaskDetailsDrawerProps,
  "task" | "status" | "priority" | "assignee"
>) {
  const priorityDefinition = PRIORITIES[priority]
  const PriorityIcon = priorityDefinition.icon
  return (
    <section className="grid grid-cols-3 gap-x-4 gap-y-4">
      <Property label="Status">
        <CaseTaskStatusIcon status={status} className="size-3.5 shrink-0" />
        <span className="truncate">{CASE_TASK_STATUSES[status].label}</span>
      </Property>
      <Property label="Priority">
        <PriorityIcon
          className={cn("size-3.5 shrink-0", priorityIconTone(priority))}
        />
        <span className="truncate">{priorityDefinition.label}</span>
      </Property>
      <Property label="Assignee">
        {assignee ? (
          <>
            <UserAvatar
              alt={assignee.firstName || assignee.email}
              email={assignee.email}
              firstName={assignee.firstName}
              className="size-4 shrink-0"
              fallbackClassName="text-[10px]"
            />
            <span className="truncate">{assignee.email}</span>
          </>
        ) : (
          <span className="text-muted-foreground">Unassigned</span>
        )}
      </Property>
      <Property label="Created">
        <span>{relativeLabel(task.created_at)}</span>
      </Property>
      <Property label="Updated">
        <span>{relativeLabel(task.updated_at)}</span>
      </Property>
    </section>
  )
}

function ResponseActionSection({
  responseAction,
  onRun,
  runPending,
  taskId,
  workspaceId,
}: Pick<
  CaseTaskDetailsDrawerProps,
  "responseAction" | "onRun" | "runPending" | "workspaceId"
> & { taskId: string }) {
  const checkRun = useCheckResponseActionRun(workspaceId)
  const [checkConfirmOpen, setCheckConfirmOpen] = useState(false)

  function handleCheck() {
    if (!responseAction) return
    checkRun.mutate(
      { responseActionId: responseAction.id, caseTaskId: taskId },
      {
        onSuccess: () =>
          toast({
            title: "Check started",
            description: responseAction.title,
          }),
        onError: (error) =>
          toast({
            title: "Could not start check",
            description: error.message,
            variant: "destructive",
          }),
      }
    )
  }

  if (!responseAction) {
    return (
      <DetailCard title="Response action" count={0}>
        <p className="px-3 py-2.5 text-xs text-muted-foreground">
          No response action set. Right-click the task to set one.
        </p>
      </DetailCard>
    )
  }
  const isWorkflow = responseAction.kind === "workflow"
  const target = isWorkflow
    ? responseAction.workflow_alias
    : responseAction.action_name
  const kind = isWorkflow ? "Workflow" : "Action"
  const slots = [responseAction.check, responseAction.revert].filter(
    (slot) => slot != null
  ).length
  return (
    <DetailCard title="Response action" count={1 + slots}>
      <button
        type="button"
        aria-label="Run"
        aria-disabled={runPending}
        onClick={runPending ? undefined : onRun}
        className={cn(SLOT_ROW_CLASS, "px-3 py-2.5")}
      >
        <IconTile>
          <ResponseActionIcon
            responseAction={responseAction}
            className="size-4 rounded-sm"
            iconClassName="size-4"
            fallback={<Workflow className="size-4 text-muted-foreground" />}
          />
        </IconTile>
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-xs font-medium">
            {responseAction.title}
          </span>
          <span className="flex min-w-0 items-center gap-1.5 text-[11px] text-muted-foreground">
            <span className="truncate">
              {kind}
              {target ? " · " : null}
              {target ? (
                <span className={cn(!isWorkflow && "font-mono")}>{target}</span>
              ) : null}
            </span>
            <span className="flex shrink-0 items-center gap-1">
              {responseAction.revertible ? (
                <Undo2 className="size-3" />
              ) : (
                <CircleAlert className="size-3" />
              )}
              {responseAction.revertible ? "Revertible" : "Non-revertible"}
            </span>
          </span>
        </span>
        <SlotHint icon={<Zap className="size-3" />}>Run</SlotHint>
      </button>
      {responseAction.check ? (
        <CallRow
          label="Check target"
          call={responseAction.check}
          actionLabel="Check"
          disabled={checkRun.isPending}
          onClick={() => setCheckConfirmOpen(true)}
        >
          <SlotHint icon={<CircleCheck className="size-3" />}>Check</SlotHint>
        </CallRow>
      ) : null}
      {responseAction.revert ? (
        <CallRow label="Revert" call={responseAction.revert}>
          <span className="shrink-0 text-[11px] text-muted-foreground">
            From a completed run
          </span>
        </CallRow>
      ) : null}
      {responseAction.description ? (
        <p className="border-t px-3 py-2.5 text-xs text-muted-foreground">
          {responseAction.description}
        </p>
      ) : null}
      <CaseTaskRunConfirmDialog
        open={checkConfirmOpen}
        onOpenChange={setCheckConfirmOpen}
        title="Run this check?"
        description={`The check for "${responseAction.title}" starts as soon as you confirm.`}
        confirmLabel="Check"
        onConfirm={handleCheck}
      />
    </DetailCard>
  )
}

/** The bordered square a workflow or action icon sits in. */
function IconTile({ children }: { children: ReactNode }) {
  return (
    <span className="flex size-7 shrink-0 items-center justify-center rounded-md border">
      {children}
    </span>
  )
}

/**
 * A whole response action row that starts a run when clicked. Pending rows
 * are `aria-disabled`, not `disabled`, so a closing confirmation can still
 * return focus to them.
 */
const SLOT_ROW_CLASS =
  "group/slot flex w-full items-center gap-3 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring aria-disabled:pointer-events-none aria-disabled:opacity-50"

/** The muted icon and verb at a clickable row's right edge. */
function SlotHint({
  icon,
  children,
}: {
  icon: ReactNode
  children: ReactNode
}) {
  return (
    <span className="flex shrink-0 items-center gap-1 text-[11px] text-muted-foreground transition-colors group-hover/slot:text-foreground group-focus-visible/slot:text-foreground">
      {icon}
      {children}
    </span>
  )
}

/** A row naming the workflow or action a response action checks or reverts with. */
function CallRow({
  label,
  call,
  actionLabel,
  disabled,
  onClick,
  children,
}: {
  label: string
  call: ResponseActionCallRead
  /** Set with `onClick` to make the whole row start a run. */
  actionLabel?: string
  disabled?: boolean
  onClick?: () => void
  children: ReactNode
}) {
  const isAction = call.action_name != null
  const name = isAction
    ? call.action_name
    : (call.workflow_title ?? call.workflow_alias ?? "Workflow")
  const content = (
    <>
      <IconTile>
        {isAction ? (
          getIcon(call.action_name ?? "", {
            className: "size-4 shrink-0 rounded-sm",
            inline: true,
          })
        ) : (
          <Workflow className="size-4 text-muted-foreground" />
        )}
      </IconTile>
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="text-[11px] text-muted-foreground">{label}</span>
        <span className={cn("truncate text-xs", isAction && "font-mono")}>
          {name}
        </span>
      </span>
      {children}
    </>
  )
  if (onClick) {
    return (
      <button
        type="button"
        aria-label={actionLabel}
        aria-disabled={disabled}
        onClick={disabled ? undefined : onClick}
        className={cn(SLOT_ROW_CLASS, "border-t px-3 py-2")}
      >
        {content}
      </button>
    )
  }
  return (
    <div className="flex items-center gap-3 border-t px-3 py-2">{content}</div>
  )
}

/**
 * What the run starts with: the response action's saved arguments for an
 * action; for a workflow, its saved inputs overlaid with the task's defaults.
 */
function InputsSection({
  task,
  responseAction,
}: Pick<CaseTaskDetailsDrawerProps, "task" | "responseAction">) {
  const inputs =
    responseAction?.kind === "action"
      ? responseAction.args
      : { ...(responseAction?.args ?? {}), ...task.default_trigger_values }
  const entries = Object.entries(inputs ?? {})
  if (entries.length === 0) {
    return null
  }
  return (
    <DetailCard title="Inputs" count={entries.length}>
      <dl className="divide-y">
        {entries.map(([key, value]) => (
          <div key={key} className="flex items-baseline gap-3 px-3 py-2">
            <dt className="w-1/3 shrink-0 truncate font-mono text-[11px] text-muted-foreground">
              {key}
            </dt>
            <dd className="min-w-0 flex-1 break-words font-mono text-[11px]">
              {typeof value === "string" ? value : JSON.stringify(value)}
            </dd>
          </div>
        ))}
      </dl>
    </DetailCard>
  )
}

function CaseTaskWorkflowRunsList({
  taskId,
  workspaceId,
}: {
  taskId: string
  workspaceId: string
}) {
  const {
    runs,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useCaseTaskWorkflowRuns({ workspaceId, taskId })

  let body: ReactNode
  if (isLoading) {
    body = (
      <div className="flex flex-col gap-2 p-3">
        {Array.from({ length: 3 }).map((_, index) => (
          <Skeleton key={index} className="h-9 w-full" />
        ))}
      </div>
    )
  } else if (error) {
    body = (
      <p className="px-3 py-2.5 text-xs text-red-600 dark:text-red-400">
        Failed to load runs: {error.message}
      </p>
    )
  } else if (runs.length === 0) {
    body = (
      <p className="px-3 py-2.5 text-xs text-muted-foreground">
        No runs yet. Runs started from this task show up here.
      </p>
    )
  } else {
    body = (
      <>
        <ul className="flex flex-col divide-y">
          {groupReverts(runs).map(({ run, nested }) => (
            <li key={`${run.id}:${run.run_id}`}>
              <WorkflowRunLink
                run={run}
                nested={nested}
                workspaceId={workspaceId}
              />
            </li>
          ))}
        </ul>
        {hasNextPage && (
          <div className="border-t p-1">
            <Button
              variant="ghost"
              size="sm"
              className="h-7 w-full text-xs"
              disabled={isFetchingNextPage}
              onClick={() => fetchNextPage()}
            >
              {isFetchingNextPage ? "Loading…" : "Load more"}
            </Button>
          </div>
        )}
      </>
    )
  }

  return (
    <DetailCard
      title="Runs"
      count={isLoading || error ? undefined : runs.length}
    >
      {body}
    </DetailCard>
  )
}

/**
 * Runs in list order, with each revert moved under the run it reverts. A reset
 * run shares its execution ID with the run it reset, so the reverted run is
 * the one that names the revert, not any run with a matching ID. A revert no
 * run on the page names stays where it is.
 */
function groupReverts(
  runs: readonly WorkflowRunReadMinimal[]
): { run: WorkflowRunReadMinimal; nested: boolean }[] {
  const originals = runs.filter((run) => !run.reverts_wf_exec_id)
  // A reset run shares its execution ID with the run it replaced, so a revert
  // is matched to its run by the run ID as well.
  const nestedUnder = new Map<
    WorkflowRunReadMinimal,
    WorkflowRunReadMinimal[]
  >()
  for (const run of runs) {
    if (!run.reverts_wf_exec_id) {
      continue
    }
    const owner = originals.find(
      (original) =>
        original.id === run.reverts_wf_exec_id &&
        original.run_id === run.reverts_run_id
    )
    if (owner) {
      nestedUnder.set(owner, [...(nestedUnder.get(owner) ?? []), run])
    }
  }
  const nested = new Set([...nestedUnder.values()].flat())
  const grouped: { run: WorkflowRunReadMinimal; nested: boolean }[] = []
  for (const run of runs) {
    if (nested.has(run)) {
      continue
    }
    grouped.push({ run, nested: false })
    for (const revert of nestedUnder.get(run) ?? []) {
      grouped.push({ run: revert, nested: true })
    }
  }
  return grouped
}

function executionHref(
  workspaceId: string,
  run: WorkflowRunReadMinimal
): string | null {
  if (!run.workflow_id) {
    return null
  }
  try {
    const [, executionSuffix] = parseExecutionId(run.id)
    return `/workspaces/${workspaceId}/workflows/${run.workflow_id}/executions/${executionSuffix}`
  } catch {
    return null
  }
}

function relativeLabel(timestamp: string): string {
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) {
    return "-"
  }
  return formatDistanceToNow(date, { addSuffix: true })
}

function WorkflowRunLink({
  run,
  nested = false,
  workspaceId,
}: {
  run: WorkflowRunReadMinimal
  /** Indents a revert listed under the run it reverts. */
  nested?: boolean
  workspaceId: string
}) {
  // The API names an action run after the action and gives it no workflow
  // ID. A run with no title has nothing in this workspace left to open.
  const href =
    run.workflow_title != null ? executionHref(workspaceId, run) : null
  const title = run.workflow_title ?? "Untitled workflow"
  let runKind: string | null = null
  if (run.check) {
    runKind = "Check"
  } else if (run.reverts_wf_exec_id) {
    runKind = "Revert"
  }
  const content = (
    <>
      <WorkflowExecutionStatusIcon
        status={run.status}
        className="size-4 shrink-0"
      />
      <div className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-xs font-medium">{title}</span>
        <span className="truncate text-[11px] text-muted-foreground">
          {runKind ? `${runKind} · ` : null}
          {undoSlugify(run.status.toLowerCase())} ·{" "}
          {relativeLabel(run.start_time)}
        </span>
      </div>
    </>
  )
  const className = cn(
    "flex min-w-0 flex-1 items-center gap-3 py-2 pr-3",
    nested ? "pl-10" : "pl-3"
  )
  const revertRun = useRevertResponseActionRun(workspaceId)
  const [revertConfirmOpen, setRevertConfirmOpen] = useState(false)
  // A started revert re-renders the list and removes the Revert control, and
  // either drops focus to the page behind the drawer. Until focus moves
  // elsewhere, hold it on the control, then on the row once the control is gone.
  const rowRef = useRef<HTMLDivElement>(null)
  const revertControlRef = useRef<HTMLButtonElement>(null)
  const holdFocusRef = useRef(false)
  useEffect(() => {
    if (!holdFocusRef.current) {
      return
    }
    const active = document.activeElement
    if (active && active !== document.body) {
      // The row has it, or the user moved on
      holdFocusRef.current =
        active === revertControlRef.current ||
        Boolean(active.closest("[role=alertdialog]"))
      return
    }
    const target = revertControlRef.current ?? rowRef.current
    target?.focus()
    holdFocusRef.current = target === revertControlRef.current
  })

  function handleRevert() {
    holdFocusRef.current = true
    revertRun.mutate(run.id, {
      onSuccess: () => toast({ title: "Revert started", description: title }),
      onError: (error) => {
        const detail = (error.body as { detail?: unknown } | undefined)?.detail
        let description = error.message
        if (typeof detail === "string") {
          description = detail
        } else if (
          detail &&
          typeof detail === "object" &&
          "message" in detail &&
          typeof detail.message === "string"
        ) {
          description = detail.message
        }
        toast({
          title: "Failed to revert run",
          description,
          variant: "destructive",
        })
      },
    })
  }

  let revertState: ReactNode = null
  if (run.check || run.reverts_wf_exec_id) {
    revertState = null
  } else if (run.revertible) {
    revertState = (
      <button
        ref={revertControlRef}
        type="button"
        className="mr-2 flex h-6 shrink-0 items-center gap-1 rounded px-1 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring aria-disabled:pointer-events-none aria-disabled:opacity-50"
        aria-disabled={revertRun.isPending}
        onClick={
          revertRun.isPending ? undefined : () => setRevertConfirmOpen(true)
        }
      >
        <Undo2 className="size-3" />
        {run.reverted_by_wf_exec_id ? "Retry revert" : "Revert"}
      </button>
    )
  } else if (run.reverted_by_wf_exec_id) {
    revertState = (
      <span className="mr-3 flex shrink-0 items-center gap-1 text-[11px] text-muted-foreground">
        <Undo2 className="size-3" />
        Reverted
      </span>
    )
  }

  return (
    <div
      ref={rowRef}
      tabIndex={-1}
      className="flex items-center focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
    >
      {href ? (
        <Link href={href} className={`${className} hover:bg-muted/50`}>
          {content}
        </Link>
      ) : (
        <div className={className}>{content}</div>
      )}
      {revertState}
      <CaseTaskRunConfirmDialog
        open={revertConfirmOpen}
        onOpenChange={setRevertConfirmOpen}
        title={
          run.reverted_by_wf_exec_id ? "Retry this revert?" : "Revert this run?"
        }
        description={`The revert of "${title}" starts as soon as you confirm.`}
        confirmLabel="Revert"
        onConfirm={handleRevert}
      />
    </div>
  )
}
