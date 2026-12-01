"use client"

import { formatDistanceToNow } from "date-fns"
import Link from "next/link"
import type { CaseTaskRead, WorkflowRunReadMinimal } from "@/client"
import { CaseValueDrawer } from "@/components/cases/case-value-drawer"
import { WorkflowExecutionStatusIcon } from "@/components/executions/nav"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { useCaseTaskWorkflowRuns } from "@/hooks/use-workflow-runs"
import { parseExecutionId } from "@/lib/event-history"
import { undoSlugify } from "@/lib/utils"

/** Props for {@link CaseTaskWorkflowRunsDrawer}. */
export interface CaseTaskWorkflowRunsDrawerProps {
  task: CaseTaskRead
  /** Title of the task's action, when it runs an action rather than a workflow. */
  actionTitle?: string | null
  workspaceId: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * Every run started from a case task, newest first, in the case page's
 * non-modal left drawer. Each workflow run links to its execution view; an
 * action run has no workflow to open.
 */
export function CaseTaskWorkflowRunsDrawer({
  task,
  actionTitle,
  workspaceId,
  open,
  onOpenChange,
}: CaseTaskWorkflowRunsDrawerProps) {
  return (
    <CaseValueDrawer
      open={open}
      onOpenChange={onOpenChange}
      title="Workflow runs"
      description={task.title}
    >
      {open && (
        <CaseTaskWorkflowRunsList
          taskId={task.id}
          actionTitle={actionTitle ?? null}
          workspaceId={workspaceId}
        />
      )}
    </CaseValueDrawer>
  )
}

function CaseTaskWorkflowRunsList({
  taskId,
  actionTitle,
  workspaceId,
}: {
  taskId: string
  actionTitle: string | null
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

  if (isLoading) {
    return (
      <div className="flex flex-col gap-2 p-4">
        {Array.from({ length: 3 }).map((_, index) => (
          <Skeleton key={index} className="h-10 w-full" />
        ))}
      </div>
    )
  }

  if (error) {
    return (
      <p className="p-4 text-xs text-red-600 dark:text-red-400">
        Failed to load workflow runs: {error.message}
      </p>
    )
  }

  if (runs.length === 0) {
    return (
      <p className="p-4 text-xs text-muted-foreground">
        No workflow runs yet. Runs started from this task show up here.
      </p>
    )
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <ul className="flex flex-col py-1">
        {runs.map((run) => (
          <li key={`${run.id}:${run.run_id}`}>
            <WorkflowRunLink
              run={run}
              actionTitle={actionTitle}
              workspaceId={workspaceId}
            />
          </li>
        ))}
      </ul>
      {hasNextPage && (
        <div className="px-4 pb-4">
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
    </div>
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

function startedLabel(startTime: string): string {
  const date = new Date(startTime)
  if (Number.isNaN(date.getTime())) {
    return "-"
  }
  return formatDistanceToNow(date, { addSuffix: true })
}

function WorkflowRunLink({
  run,
  actionTitle,
  workspaceId,
}: {
  run: WorkflowRunReadMinimal
  actionTitle: string | null
  workspaceId: string
}) {
  // A run without a workflow title did not come from a workflow in this
  // workspace: it is an action run, which has no execution view to open.
  const isWorkflowRun = run.workflow_title != null
  const href = isWorkflowRun ? executionHref(workspaceId, run) : null
  const title = run.workflow_title ?? actionTitle ?? "Untitled workflow"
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
          {startedLabel(run.start_time)}
        </span>
      </div>
    </>
  )
  const className = "flex items-center gap-3 px-4 py-2"

  if (!href) {
    return <div className={className}>{content}</div>
  }
  return (
    <Link href={href} className={`${className} hover:bg-muted/50`}>
      {content}
    </Link>
  )
}
