"use client"

import { formatDistanceToNow } from "date-fns"
import {
  ArrowLeft,
  ArrowUpRight,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  MousePointerClick,
  Undo2,
  Workflow,
  Zap,
} from "lucide-react"
import Link from "next/link"
import {
  type ReactNode,
  type RefObject,
  useEffect,
  useRef,
  useState,
} from "react"
import type {
  ApiError,
  CasePriority,
  CaseTaskRead,
  CaseTaskStatus,
  ResponseActionCallRead,
  ResponseActionRead,
  WorkflowRunReadMinimal,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CaseCommentViewer } from "@/components/cases/case-description-editor"
import { CASE_AGENT_SESSION_PARAM } from "@/components/cases/case-panels"
import type { CaseTaskAssigneeDisplay } from "@/components/cases/case-task-fields"
import { CaseTaskRunConfirmDialog } from "@/components/cases/case-task-run-confirm-dialog"
import { CaseTaskRunResults } from "@/components/cases/case-task-run-results"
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
import { ScrollArea } from "@/components/ui/scroll-area"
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
  const [selected, setSelected] = useState<{
    taskId: string
    run: WorkflowRunReadMinimal
  } | null>(null)
  // A run is shown only for the task it was selected on, while the drawer is open
  const selectedRun = open && selected?.taskId === task.id ? selected.run : null
  // Going back returns focus to the row the run was opened from
  const runRowRef = useRef<HTMLElement | null>(null)
  const backRef = useRef<HTMLButtonElement>(null)
  const restoreFocusRef = useRef(false)
  useEffect(() => {
    if (selectedRun) {
      backRef.current?.focus()
    } else if (restoreFocusRef.current) {
      restoreFocusRef.current = false
      runRowRef.current?.focus()
    }
  }, [selectedRun])
  useEffect(() => {
    if (!open) setSelected(null)
  }, [open])

  function handleSelectRun(run: WorkflowRunReadMinimal, row: HTMLElement) {
    runRowRef.current = row
    setSelected({ taskId: task.id, run })
  }

  function handleBack() {
    restoreFocusRef.current = true
    setSelected(null)
  }

  return (
    <CaseValueDrawer
      open={open}
      onOpenChange={onOpenChange}
      title={task.title}
      description="Case task"
    >
      {open && (
        <ScrollArea className="h-full [&>[data-radix-scroll-area-viewport]>div]:!block">
          {selectedRun ? (
            <CaseTaskRunDetail
              run={selectedRun}
              workspaceId={workspaceId}
              backRef={backRef}
              onBack={handleBack}
            />
          ) : null}
          {/* Kept mounted so the runs list keeps its pages and scroll position */}
          <div
            hidden={selectedRun !== null}
            className={cn(
              "flex flex-col gap-6 p-4",
              selectedRun !== null && "hidden"
            )}
          >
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
              caseId={task.case_id}
              workspaceId={workspaceId}
              onSelectRun={handleSelectRun}
            />
          </div>
        </ScrollArea>
      )}
    </CaseValueDrawer>
  )
}

/**
 * One workflow or action run in place of the task: its inputs, result and
 * error, with a control that goes back to the task.
 */
function CaseTaskRunDetail({
  run,
  workspaceId,
  backRef,
  onBack,
}: {
  run: WorkflowRunReadMinimal
  workspaceId: string
  backRef: RefObject<HTMLButtonElement>
  onBack: () => void
}) {
  const title = run.workflow_title ?? "Untitled workflow"
  const runHref =
    run.workflow_title != null ? executionHref(workspaceId, run) : null
  return (
    <div className="flex flex-col gap-4 p-4">
      <div className="flex items-center justify-between">
        <button
          ref={backRef}
          type="button"
          className={RUN_ROW_CONTROL_CLASS}
          onClick={onBack}
        >
          <ArrowLeft className="size-3" />
          Back to task
        </button>
        {runHref ? (
          <Link
            href={runHref}
            aria-label={`Open run: ${title}`}
            className={RUN_ROW_CONTROL_CLASS}
          >
            <ArrowUpRight className="size-3" />
            Open
          </Link>
        ) : null}
      </div>
      <div className="flex min-w-0 items-center gap-3">
        <WorkflowExecutionStatusIcon
          status={run.status}
          className="size-4 shrink-0"
        />
        <div className="flex min-w-0 flex-1 flex-col">
          <h3 className="truncate text-sm font-medium">{title}</h3>
          <span className="truncate text-[11px] text-muted-foreground">
            {runSummary(run)}
          </span>
        </div>
      </div>
      <CaseTaskRunResults run={run} />
    </div>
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
            description: apiErrorDetail(error),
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
  let target = responseAction.action_name
  let kind = "Action"
  if (isWorkflow) {
    target = responseAction.workflow_alias
    kind = "Workflow"
  } else if (responseAction.kind === "agent") {
    target = responseAction.agent
    kind = "Agent"
  }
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

/** A row naming the workflow, action or agent a response action checks or reverts with. */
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
  let name = call.workflow_title ?? call.workflow_alias ?? "Workflow"
  let icon = <Workflow className="size-4 text-muted-foreground" />
  if (isAction) {
    name = call.action_name ?? ""
    icon = getIcon(name, {
      className: "size-4 shrink-0 rounded-sm",
      inline: true,
    })
  } else if (call.agent != null) {
    name = call.agent_name ?? call.agent
    icon = <MousePointerClick className="size-4 text-muted-foreground" />
  }
  const content = (
    <>
      <IconTile>{icon}</IconTile>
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
 * action; for a workflow, its saved inputs overlaid with the task's defaults;
 * for an agent, its prompt.
 */
function InputsSection({
  task,
  responseAction,
}: Pick<CaseTaskDetailsDrawerProps, "task" | "responseAction">) {
  if (responseAction?.kind === "agent") {
    if (!responseAction.prompt) {
      return null
    }
    return (
      <DetailCard title="Prompt">
        <p className="whitespace-pre-wrap break-words px-3 py-2.5 font-mono text-[11px]">
          {responseAction.prompt}
        </p>
      </DetailCard>
    )
  }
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
  caseId,
  workspaceId,
  onSelectRun,
}: {
  taskId: string
  caseId: string
  workspaceId: string
  onSelectRun: SelectRun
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
              <WorkflowRunRow
                run={run}
                nested={nested}
                workspaceId={workspaceId}
                caseId={caseId}
                onSelect={onSelectRun}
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

/** Where an agent run opens: its session in the case's Agent sessions tab. */
function agentSessionHref({
  workspaceId,
  caseId,
  sessionId,
}: {
  workspaceId: string
  caseId: string
  sessionId: string | null | undefined
}): string {
  const params = new URLSearchParams({ tab: "agent-sessions" })
  if (sessionId) {
    params.set(CASE_AGENT_SESSION_PARAM, sessionId)
  }
  return `/workspaces/${workspaceId}/cases/${caseId}?${params.toString()}`
}

type SelectRun = (run: WorkflowRunReadMinimal, row: HTMLElement) => void

/** What kind of run it is, its status and when it started, on one line. */
function runSummary(run: WorkflowRunReadMinimal): string {
  let kind = ""
  if (run.check) {
    kind = "Check · "
  } else if (run.reverts_wf_exec_id) {
    kind = "Revert · "
  }
  return `${kind}${runStatusLabel(run)} · ${relativeLabel(run.start_time)}`
}

function runStatusLabel(run: WorkflowRunReadMinimal): string {
  if (run.awaiting_approval && run.status === "RUNNING") {
    return "Awaiting approval"
  }
  return undoSlugify(run.status.toLowerCase())
}

/** What the API said went wrong, or the error's own message. */
function apiErrorDetail(error: ApiError): string {
  const detail = (error.body as { detail?: unknown } | undefined)?.detail
  if (typeof detail === "string") {
    return detail
  }
  if (
    detail &&
    typeof detail === "object" &&
    "message" in detail &&
    typeof detail.message === "string"
  ) {
    return detail.message
  }
  return error.message
}

const RUN_ROW_CONTROL_CLASS =
  "flex h-6 shrink-0 items-center gap-1 rounded px-1 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring aria-disabled:pointer-events-none aria-disabled:opacity-50"

/**
 * A run started from the task. A workflow or action run opens its inputs,
 * result and error in the drawer; an agent run opens its session instead.
 */
function WorkflowRunRow({
  run,
  nested = false,
  workspaceId,
  caseId,
  onSelect,
}: {
  run: WorkflowRunReadMinimal
  /** Indents a revert listed under the run it reverts. */
  nested?: boolean
  workspaceId: string
  caseId: string
  /** Opens the results of a workflow or action run. */
  onSelect: SelectRun
}) {
  const isAgent = run.agent_preset_id != null || run.agent_session_id != null
  // The API names an action run after the action and gives it no workflow
  // ID. A run with no title has nothing in this workspace left to open.
  const runHref =
    !isAgent && run.workflow_title != null
      ? executionHref(workspaceId, run)
      : null
  const title =
    run.workflow_title ??
    run.agent_name ??
    (isAgent ? "Deleted agent" : "Untitled workflow")
  const content = (
    <>
      <WorkflowExecutionStatusIcon
        status={run.status}
        className="size-4 shrink-0"
      />
      <div className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-xs font-medium">{title}</span>
        <span className="truncate text-[11px] text-muted-foreground">
          {runSummary(run)}
        </span>
      </div>
    </>
  )
  const className = cn(
    "flex min-w-0 flex-1 items-center gap-3 py-2 pr-3 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
    nested ? "pl-10" : "pl-3"
  )
  const revertRun = useRevertResponseActionRun(workspaceId)
  const [revertConfirmOpen, setRevertConfirmOpen] = useState(false)
  const checkRun = useCheckResponseActionRun(workspaceId)
  const [checkConfirmOpen, setCheckConfirmOpen] = useState(false)
  // The check of a finished run reads its inputs and what it returned
  const checkOf = run.checkable ? run.response_action_id : null

  function handleCheck() {
    if (!checkOf) return
    checkRun.mutate(
      { responseActionId: checkOf, wfExecId: run.id },
      {
        onSuccess: () => toast({ title: "Check started", description: title }),
        onError: (error) =>
          toast({
            title: "Could not start check",
            description: apiErrorDetail(error),
            variant: "destructive",
          }),
      }
    )
  }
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
      onError: (error) =>
        toast({
          title: "Failed to revert run",
          description: apiErrorDetail(error),
          variant: "destructive",
        }),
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
        className={cn(RUN_ROW_CONTROL_CLASS, "mr-2")}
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
      className="focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
    >
      <div className="flex items-center">
        {isAgent ? (
          <Link
            href={agentSessionHref({
              workspaceId,
              caseId,
              sessionId: run.agent_session_id,
            })}
            aria-label={`Open session: ${title}`}
            className={className}
          >
            {content}
            <span className="flex shrink-0 items-center gap-1 text-[11px] text-muted-foreground">
              <MousePointerClick className="size-3" />
              Session
            </span>
          </Link>
        ) : (
          <button
            type="button"
            aria-label={`View results: ${title}`}
            onClick={(event) => onSelect(run, event.currentTarget)}
            className={className}
          >
            {content}
            <ChevronRight className="size-3.5 shrink-0 text-muted-foreground" />
          </button>
        )}
        {runHref ? (
          <Link
            href={runHref}
            aria-label={`Open run: ${title}`}
            className={cn(RUN_ROW_CONTROL_CLASS, "mr-2")}
          >
            <ArrowUpRight className="size-3" />
            Open
          </Link>
        ) : null}
        {checkOf ? (
          <button
            type="button"
            aria-label="Check run"
            className={cn(RUN_ROW_CONTROL_CLASS, "mr-2")}
            aria-disabled={checkRun.isPending}
            onClick={
              checkRun.isPending ? undefined : () => setCheckConfirmOpen(true)
            }
          >
            <CircleCheck className="size-3" />
            Check
          </button>
        ) : null}
        {revertState}
      </div>
      <CaseTaskRunConfirmDialog
        open={checkConfirmOpen}
        onOpenChange={setCheckConfirmOpen}
        title="Check this run?"
        description={`The check of "${title}" starts as soon as you confirm. It reads the inputs and the result of this run.`}
        confirmLabel="Check"
        onConfirm={handleCheck}
      />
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
