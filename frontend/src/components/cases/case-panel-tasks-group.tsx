"use client"

import { Plus } from "lucide-react"
import { useCallback, useEffect, useMemo, useState } from "react"
import type {
  CaseRead,
  CaseTaskRead,
  CaseTaskStatus,
  ResponseActionRead,
} from "@/client"
import { CASE_PANEL_GROUP_LABEL_CLASS } from "@/components/cases/case-panel-common"
import type { CaseTaskProgress } from "@/components/cases/case-panel-switcher"
import { CaseTaskDetailsDrawer } from "@/components/cases/case-task-details-drawer"
import { CaseTaskFieldMenu } from "@/components/cases/case-task-field-menu"
import {
  isCaseTaskStatus,
  STATUS_MENU_ITEMS,
  toAssigneeDisplay,
} from "@/components/cases/case-task-fields"
import { CaseTaskProgressRing } from "@/components/cases/case-task-progress-ring"
import { CaseTaskRunConfirmDialog } from "@/components/cases/case-task-run-confirm-dialog"
import {
  CASE_TASK_STATUSES,
  CaseTaskStatusIcon,
  isCaseTaskDone,
  sortCaseTasksByUrgency,
} from "@/components/cases/case-task-status"
import { WorkflowTriggerDialog } from "@/components/cases/workflow-trigger-dialog"
import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import { TooltipProvider } from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import UserAvatar from "@/components/user-avatar"
import {
  useAllResponseActions,
  useRunResponseAction,
} from "@/hooks/use-response-actions"
import { useUpdateCaseTask } from "@/lib/hooks"
import { cn } from "@/lib/utils"

/** Maximum tasks shown in the sidebar before offering a "Show N more" toggle. */
const VISIBLE_TASKS_LIMIT = 5

/** Props for {@link CasePanelTasksGroup}. */
export interface CasePanelTasksGroupProps {
  caseId: string
  workspaceId: string
  caseData: CaseRead
  tasks: readonly CaseTaskRead[] | undefined
  isLoading: boolean
  taskProgress: CaseTaskProgress
  onOpenTasksTab: () => void
}

/**
 * Resolves a task's linked response action, preferring `workflow_id` over
 * `response_action_id` to match `CaseTasksPanel`.
 */
function resolveTaskResponseAction(
  task: CaseTaskRead,
  responseActions: readonly ResponseActionRead[]
): ResponseActionRead | null {
  if (task.workflow_id) {
    const byWorkflow = responseActions.find(
      (item) => item.workflow_id === task.workflow_id
    )
    if (byWorkflow) {
      return byWorkflow
    }
  }
  if (task.response_action_id) {
    return (
      responseActions.find((item) => item.id === task.response_action_id) ??
      null
    )
  }
  return null
}

/**
 * The "Tasks" sidebar group of the case panel: a compact, Linear-style stack
 * of task rows rendered above custom fields whenever the Tasks tab is not
 * active. Each row supports one-click status updates and opens the task
 * details drawer on click.
 */
export function CasePanelTasksGroup({
  caseId,
  workspaceId,
  caseData,
  tasks,
  isLoading,
  taskProgress,
  onOpenTasksTab,
}: CasePanelTasksGroupProps) {
  const [showAll, setShowAll] = useState(false)
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null)
  const [pendingStatuses, setPendingStatuses] = useState<
    Record<string, CaseTaskStatus>
  >({})

  const setPendingStatus = useCallback(
    (taskId: string, status: CaseTaskStatus) => {
      setPendingStatuses((prev) => ({ ...prev, [taskId]: status }))
    },
    []
  )

  const clearPendingStatus = useCallback(
    (taskId: string, expectedStatus: CaseTaskStatus) => {
      setPendingStatuses((prev) => {
        if (prev[taskId] !== expectedStatus) {
          return prev
        }
        const next = { ...prev }
        delete next[taskId]
        return next
      })
    },
    []
  )

  useEffect(() => {
    if (!tasks) {
      return
    }
    setPendingStatuses((prev) => {
      const keys = Object.keys(prev)
      if (keys.length === 0) {
        return prev
      }
      const tasksById = new Map(tasks.map((task) => [task.id, task]))
      let changed = false
      const next = { ...prev }
      for (const taskId of keys) {
        const current = tasksById.get(taskId)
        if (!current || current.status === prev[taskId]) {
          delete next[taskId]
          changed = true
        }
      }
      return changed ? next : prev
    })
  }, [tasks])

  const displayProgress = useMemo<CaseTaskProgress>(() => {
    if (!tasks || Object.keys(pendingStatuses).length === 0) {
      return taskProgress
    }
    let done = 0
    for (const task of tasks) {
      const effectiveStatus = pendingStatuses[task.id] ?? task.status
      if (isCaseTaskDone(effectiveStatus)) {
        done += 1
      }
    }
    return { done, total: tasks.length }
  }, [tasks, pendingStatuses, taskProgress])

  const sortedTasks = useMemo(
    () => sortCaseTasksByUrgency(tasks ?? []),
    [tasks]
  )

  const visibleTasks = showAll
    ? sortedTasks
    : sortedTasks.slice(0, VISIBLE_TASKS_LIMIT)
  const hiddenCount = Math.max(sortedTasks.length - VISIBLE_TASKS_LIMIT, 0)

  const selectedTask = useMemo(
    () =>
      selectedTaskId
        ? (sortedTasks.find((task) => task.id === selectedTaskId) ?? null)
        : null,
    [selectedTaskId, sortedTasks]
  )

  const isInitialLoad = isLoading && tasks === undefined

  return (
    <TooltipProvider delayDuration={300}>
      <SidebarGroup className="mt-4">
        <SidebarGroupLabel
          className={cn(CASE_PANEL_GROUP_LABEL_CLASS, "justify-between")}
        >
          <span>Tasks</span>
          {displayProgress.total > 0 && (
            <button
              type="button"
              onClick={onOpenTasksTab}
              aria-label={`Open tasks tab (${displayProgress.done} of ${displayProgress.total} done)`}
              title="Open tasks tab"
              className="mr-2 flex items-center gap-1.5 rounded-sm px-1 py-0.5 text-xs font-normal tabular-nums text-muted-foreground transition-colors hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <CaseTaskProgressRing
                done={displayProgress.done}
                total={displayProgress.total}
                className="size-3"
              />
              <span>
                {displayProgress.done}/{displayProgress.total}
              </span>
            </button>
          )}
        </SidebarGroupLabel>
        <SidebarGroupContent className="px-2">
          {isInitialLoad ? (
            <div className="flex flex-col gap-1">
              <Skeleton className="h-7 w-full" />
              <Skeleton className="h-7 w-full" />
            </div>
          ) : (
            <div className="flex flex-col gap-1">
              {visibleTasks.map((task) => (
                <CasePanelTaskRow
                  key={task.id}
                  task={task}
                  caseId={caseId}
                  workspaceId={workspaceId}
                  pendingStatus={pendingStatuses[task.id]}
                  onSetPendingStatus={setPendingStatus}
                  onClearPendingStatus={clearPendingStatus}
                  onSelect={() => setSelectedTaskId(task.id)}
                />
              ))}
              {sortedTasks.length === 0 && (
                <button
                  type="button"
                  onClick={onOpenTasksTab}
                  className="-mx-2 flex h-7 w-full min-w-0 max-w-full items-center gap-2 rounded-sm px-2 text-left text-sm text-muted-foreground transition-colors hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                >
                  <Plus className="size-3.5 shrink-0" />
                  <span>Add task</span>
                </button>
              )}
              {hiddenCount > 0 && (
                <button
                  type="button"
                  className="h-7 text-left text-sm text-muted-foreground underline-offset-4 hover:underline"
                  onClick={() => setShowAll((prev) => !prev)}
                >
                  {showAll ? "Show less" : `Show ${hiddenCount} more`}
                </button>
              )}
            </div>
          )}
        </SidebarGroupContent>
      </SidebarGroup>
      {selectedTask && (
        <CasePanelTaskDrawerHost
          task={selectedTask}
          status={pendingStatuses[selectedTask.id] ?? selectedTask.status}
          caseData={caseData}
          workspaceId={workspaceId}
          open={selectedTask !== null}
          onOpenChange={(open) => {
            if (!open) {
              setSelectedTaskId(null)
            }
          }}
        />
      )}
    </TooltipProvider>
  )
}

interface CasePanelTaskRowProps {
  task: CaseTaskRead
  caseId: string
  workspaceId: string
  pendingStatus: CaseTaskStatus | undefined
  onSetPendingStatus: (taskId: string, status: CaseTaskStatus) => void
  onClearPendingStatus: (taskId: string, expectedStatus: CaseTaskStatus) => void
  onSelect: () => void
}

function CasePanelTaskRow({
  task,
  caseId,
  workspaceId,
  pendingStatus,
  onSetPendingStatus,
  onClearPendingStatus,
  onSelect,
}: CasePanelTaskRowProps) {
  const { updateTask } = useUpdateCaseTask({
    caseId,
    workspaceId,
    taskId: task.id,
  })

  const status = pendingStatus ?? task.status
  const statusDefinition = CASE_TASK_STATUSES[status]
  const done = isCaseTaskDone(status)
  const assignee = task.assignee ? toAssigneeDisplay(task.assignee) : null

  function handleStatusSelect(value: string) {
    if (!isCaseTaskStatus(value) || value === status) {
      return
    }
    onSetPendingStatus(task.id, value)
    updateTask(
      { status: value },
      {
        onError: () => {
          onClearPendingStatus(task.id, value)
        },
      }
    )
  }

  return (
    <div className="-mx-2 flex h-7 w-full min-w-0 max-w-full items-center gap-1.5 rounded-sm px-2 transition-colors hover:bg-muted/70">
      <CaseTaskFieldMenu
        items={STATUS_MENU_ITEMS}
        value={status}
        onSelect={handleStatusSelect}
        ariaLabel="Change status"
        tooltip={statusDefinition.label}
      >
        <button
          type="button"
          aria-label={`Change status: ${statusDefinition.label}`}
          className="flex size-5 shrink-0 items-center justify-center rounded transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        >
          <CaseTaskStatusIcon status={status} className="size-3.5" />
        </button>
      </CaseTaskFieldMenu>
      <button
        type="button"
        onClick={onSelect}
        aria-label={`View task details: ${task.title}`}
        title={task.title}
        className="flex h-full min-w-0 flex-1 items-center rounded-sm text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <span
          className={cn(
            "min-w-0 truncate text-sm",
            done ? "text-muted-foreground" : "text-foreground"
          )}
        >
          {task.title}
        </span>
      </button>
      {assignee && (
        <UserAvatar
          alt={assignee.firstName || assignee.email}
          email={assignee.email}
          firstName={assignee.firstName}
          className="size-4 shrink-0"
          fallbackClassName="text-[9px]"
        />
      )}
    </div>
  )
}

interface CasePanelTaskDrawerHostProps {
  task: CaseTaskRead
  status: CaseTaskStatus
  caseData: CaseRead
  workspaceId: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * Mounted only when a sidebar task is opened, so `useAllResponseActions` never
 * fires an extra network request during ordinary case loads.
 */
function CasePanelTaskDrawerHost({
  task,
  status,
  caseData,
  workspaceId,
  open,
  onOpenChange,
}: CasePanelTaskDrawerHostProps) {
  const [runDialogOpen, setRunDialogOpen] = useState(false)
  const [runConfirmOpen, setRunConfirmOpen] = useState(false)
  const { responseActions } = useAllResponseActions(workspaceId, open)
  const runResponseAction = useRunResponseAction(workspaceId)

  const responseAction = useMemo(
    () => resolveTaskResponseAction(task, responseActions),
    [task, responseActions]
  )
  const assignee = task.assignee ? toAssigneeDisplay(task.assignee) : null

  function handleRun() {
    if (!responseAction) {
      return
    }
    if (responseAction.kind === "workflow") {
      setRunDialogOpen(true)
      return
    }
    setRunConfirmOpen(true)
  }

  function startActionRun() {
    if (!responseAction) {
      return
    }
    runResponseAction.mutate(
      { responseActionId: responseAction.id, caseTaskId: task.id },
      {
        onSuccess: () => {
          toast({
            title: "Action run started",
            description: responseAction.title,
          })
        },
        onError: (error) => {
          toast({
            title: "Could not run action",
            description: error.message,
            variant: "destructive",
          })
        },
      }
    )
  }

  return (
    <>
      <CaseTaskDetailsDrawer
        task={task}
        status={status}
        priority={task.priority}
        assignee={assignee}
        responseAction={responseAction}
        onRun={handleRun}
        runPending={runResponseAction.isPending}
        workspaceId={workspaceId}
        open={open}
        onOpenChange={onOpenChange}
      />
      {responseAction ? (
        <CaseTaskRunConfirmDialog
          open={runConfirmOpen}
          onOpenChange={setRunConfirmOpen}
          title={`Run this ${responseAction.kind}?`}
          description={`"${responseAction.title}" starts as soon as you confirm.`}
          confirmLabel="Run"
          onConfirm={startActionRun}
        />
      ) : null}
      {responseAction?.kind === "workflow" && (
        <WorkflowTriggerDialog
          caseData={caseData}
          workflowId={responseAction.workflow_id ?? null}
          workflowTitle={responseAction.title}
          taskId={task.id}
          defaultTriggerValues={{
            ...(responseAction.args ?? {}),
            ...(task.default_trigger_values ?? {}),
          }}
          open={runDialogOpen}
          onOpenChange={setRunDialogOpen}
        />
      )}
    </>
  )
}
