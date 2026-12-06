"use client"

import { formatDistanceToNow } from "date-fns"
import { Eye, Play, Undo2, Workflow } from "lucide-react"
import Link from "next/link"
import type { ReactNode } from "react"
import type {
  CasePriority,
  CaseTaskRead,
  CaseTaskStatus,
  ResponseActionRead,
  WorkflowRunReadMinimal,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CaseCommentViewer } from "@/components/cases/case-description-editor"
import type { CaseTaskAssigneeDisplay } from "@/components/cases/case-task-fields"
import {
  CASE_TASK_STATUSES,
  CaseTaskStatusIcon,
  priorityIconTone,
} from "@/components/cases/case-task-status"
import { CaseValueDrawer } from "@/components/cases/case-value-drawer"
import { WorkflowExecutionStatusIcon } from "@/components/executions/nav"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { ResponseActionTypeBadge } from "@/components/response-actions/response-action-type-badge"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { toast } from "@/components/ui/use-toast"
import UserAvatar from "@/components/user-avatar"
import {
  usePreviewResponseActionRun,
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
  const previewRun = usePreviewResponseActionRun(workspaceId)

  function handlePreview() {
    if (!responseAction) return
    previewRun.mutate(
      { responseActionId: responseAction.id, caseTaskId: taskId },
      {
        onSuccess: () =>
          toast({
            title: "Preview started",
            description: responseAction.title,
          }),
        onError: (error) =>
          toast({
            title: "Could not start preview",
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
  const subtitle = isWorkflow
    ? responseAction.workflow_alias
    : responseAction.action_name
  return (
    <DetailCard title="Response action" count={1}>
      <div className="flex items-center gap-3 px-3 py-2.5">
        <ResponseActionIcon
          responseAction={responseAction}
          className="size-6 rounded border"
          iconClassName="size-3.5"
          fallback={
            <span className="flex size-6 shrink-0 items-center justify-center rounded border">
              <Workflow className="size-3.5 text-muted-foreground" />
            </span>
          }
        />
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-xs font-medium">
            {responseAction.title}
          </span>
          {subtitle ? (
            <span
              className={cn(
                "truncate text-[11px] text-muted-foreground",
                !isWorkflow && "font-mono"
              )}
            >
              {subtitle}
            </span>
          ) : null}
        </div>
        <ResponseActionTypeBadge responseAction={responseAction} />
        {responseAction.preview ? (
          <Button
            variant="outline"
            size="sm"
            className="h-7 shrink-0 gap-1.5 px-2 text-xs"
            disabled={previewRun.isPending}
            onClick={handlePreview}
          >
            <Eye className="size-3.5" />
            Preview
          </Button>
        ) : null}
        <Button
          variant="outline"
          size="sm"
          className="h-7 shrink-0 gap-1.5 px-2 text-xs"
          disabled={runPending}
          onClick={onRun}
        >
          <Play className="size-3.5" />
          Run
        </Button>
      </div>
      {responseAction.description ? (
        <p className="border-t px-3 py-2.5 text-xs text-muted-foreground">
          {responseAction.description}
        </p>
      ) : null}
    </DetailCard>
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
          {runs.map((run) => (
            <li key={`${run.id}:${run.run_id}`}>
              <WorkflowRunLink run={run} workspaceId={workspaceId} />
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
  workspaceId,
}: {
  run: WorkflowRunReadMinimal
  workspaceId: string
}) {
  // The API names an action run after the action and gives it no workflow
  // ID. A run with no title has nothing in this workspace left to open.
  const href =
    run.workflow_title != null ? executionHref(workspaceId, run) : null
  const title = run.workflow_title ?? "Untitled workflow"
  const content = (
    <>
      <WorkflowExecutionStatusIcon
        status={run.status}
        className="size-4 shrink-0"
      />
      <div className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-xs font-medium">{title}</span>
        <span className="truncate text-[11px] text-muted-foreground">
          {undoSlugify(run.status.toLowerCase())} ·{" "}
          {relativeLabel(run.start_time)}
        </span>
      </div>
    </>
  )
  const className = "flex min-w-0 flex-1 items-center gap-3 px-3 py-2"
  const revertRun = useRevertResponseActionRun(workspaceId)

  function handleRevert() {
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
  if (run.preview) {
    revertState = (
      <Badge variant="secondary" className="mr-3 shrink-0 text-[11px]">
        Preview
      </Badge>
    )
  } else if (run.reverts_wf_exec_id) {
    revertState = (
      <Badge variant="secondary" className="mr-3 shrink-0 text-[11px]">
        Revert
      </Badge>
    )
  } else if (run.revertible) {
    revertState = (
      <Button
        variant="outline"
        size="sm"
        className="mr-3 h-7 shrink-0 gap-1.5 px-2 text-xs"
        disabled={revertRun.isPending}
        onClick={handleRevert}
      >
        <Undo2 className="size-3.5" />
        {run.reverted_by_wf_exec_id ? "Retry revert" : "Revert"}
      </Button>
    )
  } else if (run.reverted_by_wf_exec_id) {
    revertState = (
      <Badge variant="secondary" className="mr-3 shrink-0 text-[11px]">
        Reverted
      </Badge>
    )
  }

  return (
    <div className="flex items-center">
      {href ? (
        <Link href={href} className={`${className} hover:bg-muted/50`}>
          {content}
        </Link>
      ) : (
        <div className={className}>{content}</div>
      )}
      {revertState}
    </div>
  )
}
