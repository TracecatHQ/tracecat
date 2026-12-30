"use client"

import {
  ArrowUpIcon,
  CircleUserRound,
  Plus,
  SignalHigh,
  Workflow,
} from "lucide-react"
import {
  type KeyboardEvent as ReactKeyboardEvent,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
} from "react"
import type {
  CaseTaskRead,
  ResponseActionRead,
  WorkspaceAssignee,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { UNASSIGNED } from "@/components/cases/case-panel-selectors"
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
  TASK_ICON_TRIGGER_CLASS,
  TASK_PILL_CLASS,
  toAssigneeDisplay,
} from "@/components/cases/case-task-fields"
import {
  CASE_TASK_STATUSES,
  CaseTaskStatusIcon,
  priorityIconTone,
} from "@/components/cases/case-task-status"
import { CaseTaskWorkflowPicker } from "@/components/cases/case-task-workflow-picker"
import { Button } from "@/components/ui/button"
import UserAvatar from "@/components/user-avatar"
import {
  CASE_TASK_DESCRIPTION_MAX_LENGTH,
  useCaseTaskForm,
} from "@/hooks/use-case-task-form"
import { cn } from "@/lib/utils"

/**
 * One line of the description textarea, and its collapsed height. Matches the
 * `leading-6` the title and description share.
 */
const DESCRIPTION_LINE_HEIGHT_PX = 24

/** A chosen assignee: avatar and first name, without the pill's border. */
const ASSIGNED_TRIGGER_CLASS =
  "flex h-6 items-center gap-1.5 rounded-md px-1 text-xs text-foreground transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"

/** Props for {@link AddTaskRow}. */
export interface AddTaskRowProps {
  /** Swaps this row out for the new-task composer. */
  onClick: () => void
}

/**
 * Muted ghost row that swaps in place for {@link CaseTaskComposer}. Built to
 * the task row's geometry — same `h-11`, same inset, same 24px leading glyph
 * slot — so the plus sits at the row's left edge, where a row's priority icon
 * does. Also the panel's only empty state: there is no separate "No tasks"
 * placeholder.
 */
export function AddTaskRow({ onClick }: AddTaskRowProps) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        CASE_TASK_ROW_CLASS,
        "flex h-11 w-full items-center gap-2 text-sm font-medium text-muted-foreground hover:bg-muted/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      )}
    >
      <span className="flex size-6 shrink-0 items-center justify-center">
        <Plus className="size-4" />
      </span>
      Create task
    </button>
  )
}

/** Props for {@link CaseTaskComposer}. */
export interface CaseTaskComposerProps {
  /** Task being edited, or `null` for the new-task composer. */
  task: CaseTaskRead | null
  caseId: string
  workspaceId: string
  responseActions: readonly ResponseActionRead[]
  members: readonly WorkspaceAssignee[]
  /** Leaves the composer: Escape, and (when editing) a saved edit. */
  onClose: () => void
}

/**
 * The one composer behind both new tasks and edits — the same form either way,
 * only the absence of a `task` distinguishes them.
 *
 * Laid out on the row's grid: the status trigger takes the row's leading glyph
 * slot and the title input starts on the row titles' left edge, so opening a
 * composer never shifts the text column. A borderless title input, a raw
 * markdown textarea (Enter for a newline, Cmd/Ctrl+Enter to submit, a silent
 * 1000-character stop), the assignee at the title row's end (a pill until
 * one is chosen), then the action pill and the circular submit shared with
 * the comment composer.
 *
 * Escape cancels and stops propagating, or it would close the whole case panel
 * in slideover/embedded mode. It never closes on blur — clicking into a picker
 * popover blurs the form and must not discard the draft. After a successful
 * create it resets and stays open with focus back in the title, for rapid
 * entry; a successful edit save closes back to the read row.
 */
export function CaseTaskComposer({
  task,
  caseId,
  workspaceId,
  responseActions,
  members,
  onClose,
}: CaseTaskComposerProps) {
  const titleRef = useRef<HTMLInputElement | null>(null)
  const descriptionRef = useRef<HTMLTextAreaElement | null>(null)

  const { form, submit, isPending } = useCaseTaskForm({
    caseId,
    workspaceId,
    task,
    onCreateSuccess: () => titleRef.current?.focus(),
    onUpdateSuccess: onClose,
  })

  // Focus via ref on mount, not `autoFocus`, so focus lands after the
  // add-row-to-composer (or row-to-composer) swap paints.
  useEffect(() => {
    titleRef.current?.focus()
  }, [])

  const { ref: registerTitleRef, ...titleField } = form.register("title")
  const { ref: registerDescriptionRef, ...descriptionField } =
    form.register("description")
  const title = form.watch("title")
  const description = form.watch("description")
  const status = form.watch("status")
  const priority = form.watch("priority")
  const assigneeId = form.watch("assignee_id")
  const responseActionId = form.watch("response_action_id")

  // Grow the description to fit its content, with a one-line floor: the
  // composer stands in for a 36px row, so it opens at the row's height and
  // grows only as the user writes.
  useLayoutEffect(() => {
    const node = descriptionRef.current
    if (node) {
      node.style.height = "0px"
      node.style.height = `${Math.max(node.scrollHeight, DESCRIPTION_LINE_HEIGHT_PX)}px`
    }
  }, [description])

  const assignee = useMemo<CaseTaskAssigneeDisplay | null>(() => {
    if (!assigneeId) {
      return null
    }
    const member = members.find((item) => item.user_id === assigneeId)
    if (member) {
      return {
        id: member.user_id,
        email: member.email,
        firstName: member.first_name,
        lastName: member.last_name,
      }
    }
    // A departed member can still be the saved assignee; fall back to the
    // task's own record so the pill keeps showing who it is.
    if (task?.assignee && task.assignee.id === assigneeId) {
      return toAssigneeDisplay(task.assignee)
    }
    return null
  }, [assigneeId, members, task])
  const assigneeShortName = assignee
    ? assignee.firstName || assignee.email
    : null

  const assigneeItems = useMemo(() => buildAssigneeItems(members), [members])

  const statusDefinition = CASE_TASK_STATUSES[status]
  const priorityDefinition = PRIORITIES[priority]
  const showPriority = hasPrioritySignal(priority)
  // Same substitution the read row makes: an unset priority shows the generic
  // signal glyph, not "unknown"'s question mark.
  const PriorityIcon = showPriority ? priorityDefinition.icon : SignalHigh
  const selectedWorkflow = responseActionId
    ? responseActions.find((item) => item.id === responseActionId)
    : undefined

  function handleFormKeyDown(event: ReactKeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Escape") {
      return
    }
    // Escape inside an open picker never reaches here — Radix portals its
    // content to document.body. This one is aimed at the case panel: without
    // stopPropagation it closes the whole panel in slideover/embedded mode
    // instead of just this composer.
    event.stopPropagation()
    event.preventDefault()
    onClose()
  }

  function handleDescriptionKeyDown(
    event: ReactKeyboardEvent<HTMLTextAreaElement>
  ) {
    // Enter falls through to the textarea's native newline; only the comment
    // composer's Cmd/Ctrl+Enter chord submits.
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault()
      if (!isPending) {
        void submit()
      }
    }
  }

  return (
    <form
      onSubmit={submit}
      onKeyDown={handleFormKeyDown}
      // The row's box, verbatim: same inset, same radius. Editing a task must
      // not redraw the line it happens on — only the text turns into fields.
      className={CASE_TASK_ROW_CLASS}
    >
      <div className="flex h-11 items-center gap-2">
        {/* Priority, then status, lead the composer exactly as they lead a
            row. */}
        <div className="flex shrink-0 items-center">
          <CaseTaskFieldMenu
            items={PRIORITY_MENU_ITEMS}
            value={priority}
            onSelect={(value) => {
              if (isCasePriority(value)) {
                form.setValue("priority", value)
              }
            }}
            ariaLabel="Set priority"
            tooltip={showPriority ? priorityDefinition.label : "Set priority"}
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
                form.setValue("status", value)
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
        {/* Typographically identical to the read row's title span, so the
            text does not shift or restyle when the field takes over. */}
        <input
          {...titleField}
          ref={(node) => {
            registerTitleRef(node)
            titleRef.current = node
          }}
          placeholder="Task title"
          aria-label="Task title"
          className="min-w-24 flex-1 bg-transparent text-sm font-medium leading-6 text-foreground outline-none placeholder:text-muted-foreground/60"
        />
        <CaseTaskFieldPicker
          items={assigneeItems}
          value={assignee?.id ?? null}
          emptyValue={UNASSIGNED}
          onSelect={(value) => form.setValue("assignee_id", value)}
          placeholder="Assign to…"
          ariaLabel="Assign to"
          tooltip={assignee ? assignee.email : "Assign to"}
        >
          <button
            type="button"
            // Names it by its visible text, so voice control can target it.
            aria-label={
              assignee ? `Assignee: ${assigneeShortName}` : "Assignee"
            }
            // Only the empty picker is a pill; a chosen assignee reads as
            // plain avatar and first name.
            className={cn(
              "min-w-0 max-w-48 shrink",
              assignee
                ? ASSIGNED_TRIGGER_CLASS
                : cn(
                    TASK_PILL_CLASS,
                    "text-muted-foreground hover:text-foreground"
                  )
            )}
          >
            {assignee ? (
              <UserAvatar
                alt={assignee.firstName || assignee.email}
                email={assignee.email}
                firstName={assignee.firstName}
                className="size-4 shrink-0"
                fallbackClassName="text-[8px]"
              />
            ) : (
              <CircleUserRound className="size-3.5 shrink-0" />
            )}
            <span className="min-w-0 truncate">
              {assignee ? assigneeShortName : "Assignee"}
            </span>
          </button>
        </CaseTaskFieldPicker>
      </div>
      {/* Raw markdown, exactly like the comment composer below the panel —
          never a rich-text editor. maxLength is the whole length story: a
          silent stop at the database limit, with no validation copy. pl-14
          lands it on the title's left edge, where the read row renders an
          expanded description. */}
      <textarea
        {...descriptionField}
        ref={(node) => {
          registerDescriptionRef(node)
          descriptionRef.current = node
        }}
        onKeyDown={handleDescriptionKeyDown}
        placeholder="Add description…"
        aria-label="Task description"
        maxLength={CASE_TASK_DESCRIPTION_MAX_LENGTH}
        rows={1}
        className="mb-1 w-full resize-none overflow-hidden bg-transparent pl-14 pr-1 text-sm leading-6 outline-none placeholder:text-muted-foreground/60"
      />
      {/* The action pill sits under the description, on the title's left
          edge, and submit takes the right end; Escape is the only cancel. */}
      <div className="flex min-w-0 items-center gap-1.5 pb-2 pl-14">
        <CaseTaskWorkflowPicker
          responseActions={responseActions}
          value={responseActionId}
          onSelect={(value) => form.setValue("response_action_id", value)}
        >
          <button
            type="button"
            // `shrink min-w-0` overrides the pill's `shrink-0`, so in a narrow
            // panel the labels truncate and submit stays reachable.
            className={cn(
              TASK_PILL_CLASS,
              "min-w-0 max-w-48 shrink",
              selectedWorkflow
                ? "text-foreground"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            <Workflow className="size-3.5 shrink-0" />
            <span className="min-w-0 truncate">
              {selectedWorkflow ? selectedWorkflow.title : "Action"}
            </span>
          </button>
        </CaseTaskWorkflowPicker>
        <Button
          type="submit"
          variant="outline"
          size="icon"
          className="ml-auto size-6 shrink-0 rounded-full border-border/70"
          disabled={isPending || !title.trim()}
          aria-label={task ? "Save task" : "Create task"}
        >
          <ArrowUpIcon className="size-3.5" />
        </Button>
      </div>
    </form>
  )
}
