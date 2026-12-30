"use client"

import {
  CircleCheck,
  CircleDot,
  CircleSlash,
  CircleUserRound,
  PanelLeft,
  Pencil,
  SignalHigh,
  Trash2,
  Undo2,
  User,
  Workflow,
} from "lucide-react"
import { useEffect, useMemo, useState } from "react"
import type {
  CasePriority,
  CaseRead,
  CaseTaskRead,
  CaseTaskStatus,
  ResponseActionRead,
  WorkspaceAssignee,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { UNASSIGNED } from "@/components/cases/case-panel-selectors"
import { CaseTaskComposer } from "@/components/cases/case-task-composer"
import { CaseTaskDetailsDrawer } from "@/components/cases/case-task-details-drawer"
import { CaseTaskFieldMenu } from "@/components/cases/case-task-field-menu"
import { CaseTaskFieldPicker } from "@/components/cases/case-task-field-picker"
import {
  buildAssigneeItems,
  CASE_TASK_ROW_CLASS,
  type CaseTaskAssigneeDisplay,
  hasPrioritySignal,
  isCasePriority,
  isCaseTaskStatus,
  PRIORITY_MENU_ITEMS,
  STATUS_MENU_ITEMS,
  sortMembersByEmail,
  TASK_ICON_TRIGGER_CLASS,
  toAssigneeDisplay,
} from "@/components/cases/case-task-fields"
import { CaseTaskRunConfirmDialog } from "@/components/cases/case-task-run-confirm-dialog"
import {
  CASE_TASK_STATUS_VALUES,
  CASE_TASK_STATUSES,
  CaseTaskStatusIcon,
  priorityIconTone,
} from "@/components/cases/case-task-status"
import { CaseTaskWorkflowCommand } from "@/components/cases/case-task-workflow-picker"
import { WorkflowTriggerDialog } from "@/components/cases/workflow-trigger-dialog"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuRadioGroup,
  RowMenuRadioItem,
  RowMenuSeparator,
  RowMenuSub,
  RowMenuSubContent,
  RowMenuSubTrigger,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import UserAvatar from "@/components/user-avatar"
import { useRunResponseAction } from "@/hooks/use-response-actions"
import { useUpdateCaseTask } from "@/lib/hooks"
import { cn } from "@/lib/utils"

/** Props for {@link CaseTaskRow}. */
export interface CaseTaskRowProps {
  task: CaseTaskRead
  /** Whether this row is the panel's one row in edit mode. */
  editing: boolean
  /** Response action linked to the task, resolved by the panel. */
  responseAction: ResponseActionRead | null
  /** The workspace's response actions, for the composer picker and submenu. */
  responseActions: readonly ResponseActionRead[]
  /** Workspace members, for the assignee palette and submenu. */
  members: readonly WorkspaceAssignee[]
  caseData: CaseRead
  caseId: string
  workspaceId: string
  /** Asks the panel to make this the row in edit mode. */
  onRequestEdit: (task: CaseTaskRead) => void
  /** Tells the panel this row left edit mode. */
  onCloseEdit: () => void
  /** Opens the delete confirm hosted by the panel. */
  onDelete: (task: CaseTaskRead) => void
}

/**
 * The run chip: a borderless 20px line of the response action's icon and
 * title, thinner than the composer's bordered pills. It fills on hover.
 */
const RUN_LABELS: Record<ResponseActionRead["kind"], string> = {
  workflow: "Run workflow",
  action: "Run action",
  agent: "Run agent",
}

const TASK_RESPONSE_CHIP_CLASS =
  "flex h-5 max-w-56 shrink-0 items-center gap-1 rounded px-1 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring aria-disabled:pointer-events-none aria-disabled:opacity-50"

/**
 * One task, as a single dense line: the priority and status glyphs, the
 * title, and a right-aligned cluster of the run chip and the assignee avatar. Every glyph in the row is its own live picker, so a status or
 * assignee change costs one click and never opens the composer. Clicking the
 * title opens {@link CaseTaskDetailsDrawer} with the description, the response
 * action, and the task's runs. There is no `⋯`: right-click is the row's menu,
 * carrying the four field submenus plus Edit and Delete. Edit mode swaps the
 * line for {@link CaseTaskComposer}.
 *
 * Every patch here is a single-field `useUpdateCaseTask` call. Never spread a
 * wider object into it: `default_trigger_values` must never ride along, or it
 * erases trigger defaults written by `WorkflowTriggerDialog`.
 */
export function CaseTaskRow({
  task,
  editing,
  responseAction,
  responseActions,
  members,
  caseData,
  caseId,
  workspaceId,
  onRequestEdit,
  onCloseEdit,
  onDelete,
}: CaseTaskRowProps) {
  if (editing) {
    return (
      <CaseTaskComposer
        task={task}
        caseId={caseId}
        workspaceId={workspaceId}
        responseActions={responseActions}
        members={members}
        onClose={onCloseEdit}
      />
    )
  }
  return (
    <CaseTaskReadRow
      task={task}
      responseAction={responseAction}
      responseActions={responseActions}
      members={members}
      caseData={caseData}
      caseId={caseId}
      workspaceId={workspaceId}
      onRequestEdit={onRequestEdit}
      onDelete={onDelete}
    />
  )
}

/**
 * In-flight single-field patches, merged over the server's task for
 * everything the read face shows and guards. `null` means explicitly
 * cleared; an absent key means "no patch in flight, read the server".
 */
interface PendingTaskPatch {
  status?: CaseTaskStatus
  priority?: CasePriority
  assignee_id?: string | null
  response_action_id?: string | null
}

/** Props for the read face of {@link CaseTaskRow}. */
interface CaseTaskReadRowProps {
  task: CaseTaskRead
  responseAction: ResponseActionRead | null
  responseActions: readonly ResponseActionRead[]
  members: readonly WorkspaceAssignee[]
  caseData: CaseRead
  caseId: string
  workspaceId: string
  onRequestEdit: (task: CaseTaskRead) => void
  onDelete: (task: CaseTaskRead) => void
}

/** The row's read face. */
function CaseTaskReadRow({
  task,
  responseAction,
  responseActions,
  members,
  caseData,
  caseId,
  workspaceId,
  onRequestEdit,
  onDelete,
}: CaseTaskReadRowProps) {
  const [contextMenuOpen, setContextMenuOpen] = useState(false)
  const [runDialogOpen, setRunDialogOpen] = useState(false)
  const [runConfirmOpen, setRunConfirmOpen] = useState(false)
  const [detailsOpen, setDetailsOpen] = useState(false)

  const { updateTask } = useUpdateCaseTask({
    caseId,
    workspaceId,
    taskId: task.id,
  })

  const sortedMembers = useMemo(() => sortMembersByEmail(members), [members])
  const assigneeItems = useMemo(() => buildAssigneeItems(members), [members])

  // Patches applied before the mutation lands. `updateTask` only invalidates
  // on success, so between a patch and the case-tasks refetch the `task` prop
  // lags the server — reading it live would pin the menus to stale values and
  // silently discard a quick re-selection of the original one. Each field is
  // reverted on mutation failure and pruned once the server reflects it, so
  // the overlay never masks a later change made elsewhere.
  const [pendingPatch, setPendingPatch] = useState<PendingTaskPatch>({})

  useEffect(() => {
    setPendingPatch((prev) => {
      const next = { ...prev }
      if (next.status === task.status) {
        delete next.status
      }
      if (next.priority === task.priority) {
        delete next.priority
      }
      if (next.assignee_id === (task.assignee?.id ?? null)) {
        delete next.assignee_id
      }
      if (next.response_action_id === (task.response_action_id ?? null)) {
        delete next.response_action_id
      }
      return Object.keys(next).length === Object.keys(prev).length ? prev : next
    })
  }, [task.status, task.priority, task.assignee?.id, task.response_action_id])

  const status = pendingPatch.status ?? task.status
  const priority = pendingPatch.priority ?? task.priority
  const assigneeId =
    pendingPatch.assignee_id !== undefined
      ? pendingPatch.assignee_id
      : (task.assignee?.id ?? null)
  const responseActionId =
    pendingPatch.response_action_id !== undefined
      ? pendingPatch.response_action_id
      : (task.response_action_id ?? null)

  // A pending assignee arrives as a bare id, so its display resolves through
  // the member list rather than the task's hydrated assignee.
  let assignee: CaseTaskAssigneeDisplay | null = null
  if (pendingPatch.assignee_id === undefined) {
    assignee = task.assignee ? toAssigneeDisplay(task.assignee) : null
  } else if (pendingPatch.assignee_id !== null) {
    const member = members.find(
      (item) => item.user_id === pendingPatch.assignee_id
    )
    assignee = member
      ? {
          id: member.user_id,
          email: member.email,
          firstName: member.first_name,
          lastName: member.last_name,
        }
      : null
  }
  // The run pill follows the overlay too, resolved from the workspace list
  // because the panel's `responseAction` prop is derived from the stale task.
  const resolvedResponseAction =
    pendingPatch.response_action_id === undefined
      ? responseAction
      : (responseActions.find(
          (item) => item.id === pendingPatch.response_action_id
        ) ?? null)
  const runLabel = RUN_LABELS[resolvedResponseAction?.kind ?? "workflow"]
  const runResponseAction = useRunResponseAction(workspaceId)

  const statusDefinition = CASE_TASK_STATUSES[status]
  const priorityDefinition = PRIORITIES[priority]
  const showPriority = hasPrioritySignal(priority)
  // Unset priority still needs a way in, so the slot keeps a generic signal
  // glyph that only surfaces on hover.
  const PriorityIcon = showPriority ? priorityDefinition.icon : SignalHigh

  // --- Single-field patches -----------------------------------------------
  function patchTask(patch: PendingTaskPatch) {
    setPendingPatch((prev) => ({ ...prev, ...patch }))
    updateTask(patch, {
      onError: () => {
        // Fall back to server truth for this field alone (the hook already
        // toasts) — unless a newer patch to it is the one on display.
        setPendingPatch((prev) => {
          const next = { ...prev }
          for (const key of Object.keys(patch) as (keyof PendingTaskPatch)[]) {
            if (next[key] === patch[key]) {
              delete next[key]
            }
          }
          return next
        })
      },
    })
  }

  function patchStatus(value: CaseTaskStatus) {
    if (value !== status) {
      patchTask({ status: value })
    }
  }

  function patchPriority(value: CasePriority) {
    if (value !== priority) {
      patchTask({ priority: value })
    }
  }

  function patchAssignee(value: string | null) {
    if (value !== assigneeId) {
      patchTask({ assignee_id: value })
    }
  }

  // Radix ContextMenu has no controlled `open`, and the palette's items are
  // cmdk items rather than menu items, so a pick closes the menu the way
  // Escape does.
  function closeContextMenu() {
    document.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true })
    )
  }

  // An action has no trigger form: it runs with its saved arguments.
  function handleRun() {
    if (!resolvedResponseAction) {
      return
    }
    if (resolvedResponseAction.kind === "workflow") {
      setRunDialogOpen(true)
      return
    }
    // An action has no trigger dialog, so confirm before it starts.
    setRunConfirmOpen(true)
  }

  function startActionRun() {
    if (!resolvedResponseAction) {
      return
    }
    runResponseAction.mutate(
      { responseActionId: resolvedResponseAction.id, caseTaskId: task.id },
      {
        onSuccess: () => {
          toast({
            title: "Action run started",
            description: resolvedResponseAction.title,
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

  function patchWorkflow(value: string | null) {
    if (value !== responseActionId) {
      patchTask({ response_action_id: value })
    }
  }

  return (
    <>
      {/* Non-modal: a modal menu that closes as the details drawer opens can
          leave the page without pointer events. */}
      <RowMenuTarget modal={false} onOpenChange={setContextMenuOpen}>
        <div
          className={cn(
            CASE_TASK_ROW_CLASS,
            "group/task",
            contextMenuOpen ? "bg-muted/50" : "hover:bg-muted/50"
          )}
        >
          <div className="flex h-11 items-center gap-2">
            {/* Priority leads, then status: both are fixed 24px glyphs,
                  so they line up as columns down the list. */}
            <div className="flex shrink-0 items-center">
              <CaseTaskFieldMenu
                items={PRIORITY_MENU_ITEMS}
                value={priority}
                onSelect={(value) => {
                  if (isCasePriority(value)) {
                    patchPriority(value)
                  }
                }}
                ariaLabel="Set priority"
                tooltip={
                  showPriority ? priorityDefinition.label : "Set priority"
                }
              >
                <button
                  type="button"
                  aria-label={`Set priority: ${priorityDefinition.label}`}
                  className={TASK_ICON_TRIGGER_CLASS}
                >
                  <PriorityIcon
                    className={cn(
                      "size-4",
                      showPriority
                        ? priorityIconTone(priority)
                        : "text-muted-foreground/50"
                    )}
                  />
                </button>
              </CaseTaskFieldMenu>
              <CaseTaskFieldMenu
                items={STATUS_MENU_ITEMS}
                value={status}
                onSelect={(value) => {
                  if (isCaseTaskStatus(value)) {
                    patchStatus(value)
                  }
                }}
                ariaLabel="Change status"
                tooltip={statusDefinition.label}
              >
                <button
                  type="button"
                  aria-label={`Change status: ${statusDefinition.label}`}
                  className={TASK_ICON_TRIGGER_CLASS}
                >
                  <CaseTaskStatusIcon status={status} className="size-4" />
                </button>
              </CaseTaskFieldMenu>
            </div>
            {/* The title is the row's way into the details drawer. It
                  fills the line and truncates rather than wrapping, so the
                  row stays one line at any width. */}
            <button
              type="button"
              aria-label={`View task details: ${task.title}`}
              onClick={() => setDetailsOpen(true)}
              className="flex h-full min-w-0 flex-1 items-center rounded text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <span className="min-w-0 truncate text-sm font-medium leading-6 text-foreground">
                {task.title}
              </span>
            </button>
            {/* Metadata cluster, right-aligned: the run chip, then the
                  assignee. The pill is the only variable-width
                  control, so it sits inside; the two fixed 24px glyphs hold
                  the right edge and line up as columns down the list. */}
            <div className="flex shrink-0 items-center gap-1.5 pl-2">
              {/* The workflow pill is the run button, and it disappears
                    entirely when no workflow is set. Picking a workflow lives
                    in the composer and the context menu. */}
              {resolvedResponseAction && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      aria-label={`${runLabel}: ${resolvedResponseAction.title}`}
                      aria-disabled={runResponseAction.isPending}
                      onClick={
                        runResponseAction.isPending ? undefined : handleRun
                      }
                      className={TASK_RESPONSE_CHIP_CLASS}
                    >
                      <ResponseActionIcon
                        responseAction={resolvedResponseAction}
                        className="size-3.5 rounded-sm"
                        iconClassName="size-3.5"
                        fallback={<Workflow className="size-3.5 shrink-0" />}
                      />
                      <span className="truncate">
                        {resolvedResponseAction.title}
                      </span>
                      {resolvedResponseAction.check ? (
                        <CircleCheck
                          aria-label="Has a check target"
                          className="size-3 shrink-0 opacity-60"
                        />
                      ) : null}
                      {resolvedResponseAction.revertible ? (
                        <Undo2
                          aria-label="Revertible"
                          className="size-3 shrink-0 opacity-60"
                        />
                      ) : null}
                    </button>
                  </TooltipTrigger>
                  <TooltipContent side="top" className="text-xs">
                    {runLabel}
                  </TooltipContent>
                </Tooltip>
              )}
              <CaseTaskFieldPicker
                items={assigneeItems}
                value={assigneeId}
                emptyValue={UNASSIGNED}
                onSelect={patchAssignee}
                placeholder="Assign to…"
                ariaLabel="Assign to"
                tooltip={assignee ? assignee.email : "Assign to"}
              >
                <button
                  type="button"
                  aria-label={
                    assignee
                      ? `Assign to: currently ${assignee.email}`
                      : "Assign to"
                  }
                  className="flex size-6 shrink-0 items-center justify-center rounded-full transition-opacity hover:opacity-80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {assignee ? (
                    <UserAvatar
                      alt={assignee.firstName || assignee.email}
                      email={assignee.email}
                      firstName={assignee.firstName}
                      className="size-5"
                      fallbackClassName="text-[10px]"
                    />
                  ) : (
                    <CircleUserRound className="size-4 text-muted-foreground/50" />
                  )}
                </button>
              </CaseTaskFieldPicker>
            </div>
            <RowMenu modal={false} onOpenChange={setContextMenuOpen}>
              <RowMenuButton className="shrink-0 opacity-0 group-hover/task:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
              <RowMenuContent className="w-48">
                <RowMenuItem
                  className="text-xs"
                  onClick={() => onRequestEdit(task)}
                >
                  <Pencil className="mr-2 size-3.5" />
                  Edit task
                </RowMenuItem>
                <RowMenuItem
                  className="text-xs"
                  onClick={() => setDetailsOpen(true)}
                >
                  <PanelLeft className="mr-2 size-3.5" />
                  View details
                </RowMenuItem>
                <RowMenuSeparator />
                <RowMenuSub>
                  <RowMenuSubTrigger className="text-xs">
                    <CircleDot className="mr-2 size-3.5" />
                    Change status
                  </RowMenuSubTrigger>
                  <RowMenuSubContent className="w-40">
                    <RowMenuRadioGroup value={status}>
                      {CASE_TASK_STATUS_VALUES.map((value) => {
                        const definition = CASE_TASK_STATUSES[value]
                        const Icon = definition.icon
                        return (
                          <RowMenuRadioItem
                            key={value}
                            value={value}
                            className="text-xs"
                            onClick={() => patchStatus(value)}
                          >
                            <Icon
                              className={cn(
                                "mr-2 size-3.5",
                                definition.iconClassName
                              )}
                            />
                            {definition.label}
                          </RowMenuRadioItem>
                        )
                      })}
                    </RowMenuRadioGroup>
                  </RowMenuSubContent>
                </RowMenuSub>
                <RowMenuSub>
                  <RowMenuSubTrigger className="text-xs">
                    <User className="mr-2 size-3.5" />
                    Assign to
                  </RowMenuSubTrigger>
                  <RowMenuSubContent className="w-56">
                    <RowMenuRadioGroup value={assigneeId ?? UNASSIGNED}>
                      <RowMenuRadioItem
                        value={UNASSIGNED}
                        className="text-xs"
                        onClick={() => patchAssignee(null)}
                      >
                        <CircleSlash className="mr-2 size-3 text-muted-foreground/50" />
                        No assignee
                      </RowMenuRadioItem>
                      {sortedMembers.map((member) => (
                        <RowMenuRadioItem
                          key={member.user_id}
                          value={member.user_id}
                          className="text-xs"
                          onClick={() => patchAssignee(member.user_id)}
                        >
                          <UserAvatar
                            alt={member.first_name || member.email}
                            email={member.email}
                            firstName={member.first_name}
                            className="mr-2 size-4"
                            fallbackClassName="text-[10px]"
                          />
                          <span className="truncate">{member.email}</span>
                        </RowMenuRadioItem>
                      ))}
                    </RowMenuRadioGroup>
                  </RowMenuSubContent>
                </RowMenuSub>
                <RowMenuSub>
                  <RowMenuSubTrigger className="text-xs">
                    <SignalHigh className="mr-2 size-3.5" />
                    Set priority
                  </RowMenuSubTrigger>
                  <RowMenuSubContent className="w-40">
                    <RowMenuRadioGroup value={priority}>
                      {Object.values(PRIORITIES).map((priority) => {
                        const Icon = priority.icon
                        return (
                          <RowMenuRadioItem
                            key={priority.value}
                            value={priority.value}
                            className="text-xs"
                            onClick={() => patchPriority(priority.value)}
                          >
                            <Icon
                              className={cn(
                                "mr-2 size-3.5",
                                priorityIconTone(priority.value)
                              )}
                            />
                            {priority.label}
                          </RowMenuRadioItem>
                        )
                      })}
                    </RowMenuRadioGroup>
                  </RowMenuSubContent>
                </RowMenuSub>
                <RowMenuSub>
                  <RowMenuSubTrigger className="text-xs">
                    <Workflow className="mr-2 size-3.5" />
                    Set action
                  </RowMenuSubTrigger>
                  <RowMenuSubContent className="w-72 p-0">
                    <CaseTaskWorkflowCommand
                      responseActions={responseActions}
                      value={responseActionId}
                      onSelect={(value) => {
                        patchWorkflow(value)
                        closeContextMenu()
                      }}
                    />
                  </RowMenuSubContent>
                </RowMenuSub>
                <RowMenuSeparator />
                <RowMenuItem
                  className="text-xs text-red-600 focus:text-red-600 dark:text-red-400 dark:focus:text-red-400"
                  onClick={() => onDelete(task)}
                >
                  <Trash2 className="mr-2 size-3.5" />
                  Delete
                </RowMenuItem>
              </RowMenuContent>
            </RowMenu>
          </div>
        </div>
      </RowMenuTarget>
      {resolvedResponseAction ? (
        <CaseTaskRunConfirmDialog
          open={runConfirmOpen}
          onOpenChange={setRunConfirmOpen}
          title={`Run this ${resolvedResponseAction.kind}?`}
          description={`"${resolvedResponseAction.title}" starts as soon as you confirm.`}
          confirmLabel="Run"
          onConfirm={startActionRun}
        />
      ) : null}
      <CaseTaskDetailsDrawer
        task={task}
        status={status}
        priority={priority}
        assignee={assignee}
        responseAction={resolvedResponseAction}
        onRun={handleRun}
        runPending={runResponseAction.isPending}
        workspaceId={workspaceId}
        open={detailsOpen}
        onOpenChange={setDetailsOpen}
      />
      {resolvedResponseAction?.kind === "workflow" && (
        <WorkflowTriggerDialog
          caseData={caseData}
          workflowId={resolvedResponseAction.workflow_id ?? null}
          workflowTitle={resolvedResponseAction.title}
          taskId={task.id}
          defaultTriggerValues={{
            ...(resolvedResponseAction.args ?? {}),
            ...(task.default_trigger_values ?? {}),
          }}
          open={runDialogOpen}
          onOpenChange={setRunDialogOpen}
        />
      )}
    </>
  )
}
