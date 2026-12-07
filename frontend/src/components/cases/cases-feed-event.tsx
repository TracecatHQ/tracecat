import {
  BracesIcon,
  CircleDashedIcon,
  EyeIcon,
  ListTreeIcon,
  type LucideIcon,
  MessageSquareIcon,
  PaperclipIcon,
  PencilIcon,
  PlusIcon,
  TagIcon,
  TimerIcon,
  TrashIcon,
  UserIcon,
  UserXIcon,
} from "lucide-react"
import Link from "next/link"
import { Fragment, type ReactNode } from "react"
import type {
  AssigneeChangedEventRead,
  AttachmentCreatedEventRead,
  AttachmentDeletedEventRead,
  CaseDeletedEventRead,
  CaseDurationSnapshot,
  CaseEventRead,
  CaseRef,
  ClosedEventRead,
  CommentCreatedEventRead,
  CommentDeletedEventRead,
  CommentReplyCreatedEventRead,
  CommentReplyDeletedEventRead,
  CommentReplyUpdatedEventRead,
  CommentUpdatedEventRead,
  DescriptionChangedEventRead,
  DropdownValueChangedEventRead,
  DurationChangedEventRead,
  FieldChangedEventRead,
  ParentChangedEventRead,
  PayloadChangedEventRead,
  PriorityChangedEventRead,
  ReopenedEventRead,
  SeverityChangedEventRead,
  StatusChangedEventRead,
  SubCasesAddedEventRead,
  SubCasesRemovedEventRead,
  TagAddedEventRead,
  TagRemovedEventRead,
  TaskAssigneeChangedEventRead,
  TaskCreatedEventRead,
  TaskDeletedEventRead,
  TaskPriorityChangedEventRead,
  TaskStatusChangedEventRead,
  TaskUpdatedEventRead,
  TaskWorkflowChangedEventRead,
  UpdatedEventRead,
  VerdictChangedEventRead,
} from "@/client"
import { EventActor, type FeedActor } from "@/components/audit/change-actor"
import {
  PRIORITIES,
  SEVERITIES,
  STATUSES,
  VERDICTS,
} from "@/components/cases/case-categories"
import { InlineDotSeparator } from "@/components/separator"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import type { User } from "@/lib/auth"
import { caseHref } from "@/lib/cases/urls"
import { formatChangeValue } from "@/lib/change-values"
import { cn, formatFileSize } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

export function EventIcon({
  icon: Icon,
  className = "text-muted-foreground",
}: {
  icon: LucideIcon
  className?: string
}) {
  return (
    <div className="bg-background py-[2px]">
      <div
        className={cn(
          "rounded-full border border-muted-foreground/70 bg-background p-px",
          className
        )}
      >
        <Icon className="stroke-inherit/5 size-3 scale-75" strokeWidth={3} />
      </div>
    </div>
  )
}

export function AssigneeChangedEvent({
  event,
  actor,
  userMap,
}: {
  event: AssigneeChangedEventRead
  actor: FeedActor
  userMap: Record<string, User>
}) {
  const assigneeId = event.new
  if (assigneeId) {
    if (assigneeId === actor.id) {
      return (
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={UserIcon} />
          <span>
            <EventActor user={actor} /> self-assigned the case
          </span>
        </div>
      )
    }
    return (
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={UserIcon} />
        <span>
          <EventActor user={actor} /> assigned the case to{" "}
          <EventActor user={userMap[assigneeId]} />
        </span>
      </div>
    )
  }
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={UserXIcon} />
      <span>
        <EventActor user={actor} /> unassigned the case
      </span>
    </div>
  )
}

export function StatusChangedEvent({
  event,
  actor,
}: {
  event: StatusChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) {
    return null
  }
  const oldStatus = STATUSES[event.old]
  const newStatus = STATUSES[event.new]

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={newStatus.icon} className={newStatus.color} />
      <span>
        <EventActor user={actor} /> changed status from {oldStatus.label} to{" "}
        {newStatus.label}
      </span>
    </div>
  )
}

export function PriorityChangedEvent({
  event,
  actor,
}: {
  event: PriorityChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) {
    return null
  }
  const oldSeverity = PRIORITIES[event.old]
  const newPriority = PRIORITIES[event.new]

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={newPriority.icon} className={newPriority.color} />
      <span>
        <EventActor user={actor} /> changed priority from {oldSeverity.label} to{" "}
        {newPriority.label}
      </span>
    </div>
  )
}

export function SeverityChangedEvent({
  event,
  actor,
}: {
  event: SeverityChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) {
    return null
  }
  const oldSeverity = SEVERITIES[event.old]
  const newSeverity = SEVERITIES[event.new]

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={newSeverity.icon} className={newSeverity.color} />
      <span>
        <EventActor user={actor} /> changed severity from {oldSeverity.label} to{" "}
        {newSeverity.label}
      </span>
    </div>
  )
}

/** Feed entry for a case verdict being set, changed, or cleared. */
export function VerdictChangedEvent({
  event,
  actor,
}: {
  event: VerdictChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) {
    return null
  }
  const oldVerdict = event.old ? VERDICTS[event.old] : null
  const newVerdict = event.new ? VERDICTS[event.new] : null

  let description: ReactNode
  if (!newVerdict) {
    description = <>cleared verdict {oldVerdict?.label}</>
  } else if (!oldVerdict) {
    description = <>set verdict to {newVerdict.label}</>
  } else {
    description = (
      <>
        changed verdict from {oldVerdict.label} to {newVerdict.label}
      </>
    )
  }

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon
        icon={newVerdict?.icon ?? CircleDashedIcon}
        className={newVerdict?.color}
      />
      <span>
        <EventActor user={actor} /> {description}
      </span>
    </div>
  )
}

export function CaseReopenedEvent({
  event,
  actor,
}: {
  event: ReopenedEventRead
  actor: FeedActor
}) {
  const newStatus = STATUSES[event.new]
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={newStatus.icon} className={newStatus.color} />
      <span>
        <EventActor user={actor} /> reopened the case as {newStatus.label}
      </span>
    </div>
  )
}

export function CaseViewedEvent({
  event: _event,
  actor,
}: {
  event: CaseEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={EyeIcon} />
      <span>
        <EventActor user={actor} /> viewed the case
      </span>
    </div>
  )
}

export function CaseClosedEvent({
  event,
  actor,
}: {
  event: ClosedEventRead
  actor: FeedActor
}) {
  const newStatus = STATUSES[event.new]
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={newStatus.icon} className={newStatus.color} />
      <span>
        <EventActor user={actor} /> closed the case
      </span>
    </div>
  )
}

export function CaseUpdatedEvent({
  event,
  actor,
}: {
  event: UpdatedEventRead
  actor: FeedActor
}) {
  switch (event.field) {
    case "summary":
      return (
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={PencilIcon} />
          <span>
            <EventActor user={actor} />{" "}
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="cursor-default">
                    {summaryChangeText(event)}
                  </span>
                </TooltipTrigger>
                {event.old && (
                  <TooltipContent>
                    <p>Previously: {event.old}</p>
                  </TooltipContent>
                )}
              </Tooltip>
            </TooltipProvider>
          </span>
        </div>
      )
    default:
      return null
  }
}

function summaryChangeText(event: UpdatedEventRead): string {
  if (event.restored_from_version_id) {
    return `restored summary to ${event.new}`
  }
  if (event.new) {
    return `changed summary to ${event.new}`
  }
  return "removed summary"
}

/**
 * Feed line for a description edit or a restore of an earlier version.
 */
export function DescriptionChangedEvent({
  event,
  actor,
}: {
  event: DescriptionChangedEventRead
  actor: FeedActor
}) {
  const verb = event.restored_from_version_id
    ? "restored an earlier description"
    : "changed the description"
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} />{" "}
        <ChangeValuesTooltip old={event.old} next={event.new}>
          {verb}
        </ChangeValuesTooltip>
      </span>
    </div>
  )
}

const TOOLTIP_VALUE_LENGTH = 300

/** A recorded value as tooltip text, cut short if long. */
function tooltipValue(value: unknown): string {
  const text = formatChangeValue(value)
  return text.length > TOOLTIP_VALUE_LENGTH
    ? `${text.slice(0, TOOLTIP_VALUE_LENGTH)}…`
    : text
}

/** Feed text with a tooltip showing the value before and after the change. */
function ChangeValuesTooltip({
  old,
  next,
  children,
}: {
  old: unknown
  next: unknown
  children: ReactNode
}) {
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="cursor-default hover:underline">{children}</span>
        </TooltipTrigger>
        <TooltipContent className="max-w-sm">
          <span className="flex flex-wrap items-center gap-1 whitespace-pre-wrap break-words">
            <span>{tooltipValue(old)}</span>
            <span>→</span>
            <span>{tooltipValue(next)}</span>
          </span>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

/**
 * Feed line for a deleted case. Shown only where the case's events are read
 * after deletion, such as the events API.
 */
export function CaseDeletedEvent({
  event,
  actor,
}: {
  event: CaseDeletedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TrashIcon} className="text-red-600 bg-red-50" />
      <span>
        <EventActor user={actor} /> deleted the case{" "}
        <span className="font-medium">{event.snapshot.summary}</span>
      </span>
    </div>
  )
}

/**
 * Feed line for a case duration record added, edited or removed by hand.
 */
export function DurationChangedEvent({
  event,
  actor,
}: {
  event: DurationChangedEventRead
  actor: FeedActor
}) {
  let verb = "edited the duration"
  if (!event.old) {
    verb = "added the duration"
  } else if (!event.new) {
    verb = "removed the duration"
  }
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TimerIcon} />
      <span>
        <EventActor user={actor} />{" "}
        <ChangeValuesTooltip
          old={durationPeriod(event.old)}
          next={durationPeriod(event.new)}
        >
          {verb}
        </ChangeValuesTooltip>
        {event.definition_name ? (
          <span>
            {" "}
            <span className="font-medium">{event.definition_name}</span>
          </span>
        ) : null}
      </span>
    </div>
  )
}

export function FieldsChangedEvent({
  event,
  actor,
  caseFieldDisplayNameById,
}: {
  event: FieldChangedEventRead
  actor: FeedActor
  caseFieldDisplayNameById: ReadonlyMap<string, string>
}) {
  return (
    <TooltipProvider>
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={BracesIcon} />
        <div className="flex flex-wrap items-center gap-1">
          <span>
            <EventActor user={actor} /> changed fields
          </span>
          {event.changes.map(({ field, old, new: newVal }, index) => (
            <Fragment key={`${field}-${index}`}>
              <InlineDotSeparator />
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="max-w-32 truncate text-xs hover:cursor-default hover:underline">
                    {caseFieldDisplayNameById.get(field) ?? field}
                  </span>
                </TooltipTrigger>
                <TooltipContent>
                  <span className="flex items-center gap-1">
                    {!!old && (
                      <>
                        <span>{JSON.stringify(old)}</span>
                        <span>→</span>
                      </>
                    )}
                    {!!newVal && <span>{JSON.stringify(newVal)}</span>}
                  </span>
                </TooltipContent>
              </Tooltip>
            </Fragment>
          ))}
        </div>
      </div>
    </TooltipProvider>
  )
}

export function AttachmentCreatedEvent({
  event,
  actor,
}: {
  event: AttachmentCreatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PaperclipIcon} />
      <span>
        <EventActor user={actor} /> uploaded{" "}
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="cursor-default font-medium hover:underline">
                {event.file_name}
              </span>
            </TooltipTrigger>
            <TooltipContent>
              <div className="space-y-1">
                <p>Size: {formatFileSize(event.size)}</p>
                <p>Type: {event.content_type}</p>
              </div>
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
      </span>
    </div>
  )
}

export function AttachmentDeletedEvent({
  event,
  actor,
}: {
  event: AttachmentDeletedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TrashIcon} className="text-red-600 bg-red-50" />
      <span>
        <EventActor user={actor} /> deleted{" "}
        <span className="font-medium">{event.file_name}</span>
      </span>
    </div>
  )
}

export function PayloadChangedEvent({
  event,
  actor,
}: {
  event: PayloadChangedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> updated the payload
      </span>
    </div>
  )
}

export function CommentCreatedEvent({
  event: _event,
  actor,
}: {
  event: CommentCreatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={MessageSquareIcon} />
      <span>
        <EventActor user={actor} /> created a comment
      </span>
    </div>
  )
}

export function CommentReplyCreatedEvent({
  event: _event,
  actor,
}: {
  event: CommentReplyCreatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={MessageSquareIcon} />
      <span>
        <EventActor user={actor} /> replied to a comment
      </span>
    </div>
  )
}

export function CommentUpdatedEvent({
  event: _event,
  actor,
}: {
  event: CommentUpdatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> edited a comment
      </span>
    </div>
  )
}

export function CommentReplyUpdatedEvent({
  event: _event,
  actor,
}: {
  event: CommentReplyUpdatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> edited a reply
      </span>
    </div>
  )
}

export function CommentDeletedEvent({
  event,
  actor,
  userMap,
}: {
  event: CommentDeletedEventRead
  actor: FeedActor
  userMap: Record<string, User>
}) {
  const author = event.author_id ? userMap[event.author_id] : undefined
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TrashIcon} />
      <span>
        <EventActor user={actor} /> deleted a comment
        {author && author.id !== actor.id ? (
          <>
            {" "}
            by <EventActor user={author} />
          </>
        ) : null}
      </span>
    </div>
  )
}

export function CommentReplyDeletedEvent({
  event,
  actor,
  userMap,
}: {
  event: CommentReplyDeletedEventRead
  actor: FeedActor
  userMap: Record<string, User>
}) {
  const author = event.author_id ? userMap[event.author_id] : undefined
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TrashIcon} />
      <span>
        <EventActor user={actor} /> deleted a reply
        {author && author.id !== actor.id ? (
          <>
            {" "}
            by <EventActor user={author} />
          </>
        ) : null}
      </span>
    </div>
  )
}

// Task events

export function TaskCreatedEvent({
  event,
  actor,
}: {
  event: TaskCreatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PlusIcon} />
      <span>
        <EventActor user={actor} /> created the task{" "}
        <span className="font-medium">{event.title}</span>
      </span>
    </div>
  )
}

export function TaskDeletedEvent({
  event,
  actor,
}: {
  event: TaskDeletedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TrashIcon} className="text-red-600 bg-red-50" />
      <span>
        <EventActor user={actor} /> deleted the task
        {event.title ? (
          <span>
            {" "}
            <span className="font-medium">{event.title}</span>
          </span>
        ) : null}
      </span>
    </div>
  )
}

const TASK_ATTRIBUTE_LABELS: Record<string, string> = {
  title: "title",
  description: "description",
  response_action_id: "response action",
  default_trigger_values: "action inputs",
}

/**
 * Feed line for edits to a task's title, description or response action.
 */
export function TaskUpdatedEvent({
  event,
  actor,
}: {
  event: TaskUpdatedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <div className="flex flex-wrap items-center gap-1">
        <span>
          <EventActor user={actor} /> edited the task{" "}
          <span className="font-medium">{event.title}</span>
        </span>
        {event.changes.map(({ field, old, new: next }, index) => (
          <Fragment key={`${field}-${index}`}>
            <InlineDotSeparator />
            <ChangeValuesTooltip old={old} next={next}>
              {TASK_ATTRIBUTE_LABELS[field] ?? field}
            </ChangeValuesTooltip>
          </Fragment>
        ))}
      </div>
    </div>
  )
}

/** A duration record as "start to end", or null when there is none. */
function durationPeriod(
  duration: CaseDurationSnapshot | null | undefined
): string | null {
  if (!duration) {
    return null
  }
  const at = (value: string | null | undefined) =>
    value ? new Date(value).toLocaleString() : "not set"
  return `${at(duration.started_at)} to ${at(duration.ended_at)}`
}

const TASK_STATUS_LABELS: Record<
  "todo" | "in_progress" | "completed" | "blocked",
  string
> = {
  todo: "To Do",
  in_progress: "In Progress",
  completed: "Completed",
  blocked: "Blocked",
}

export function TaskStatusChangedEvent({
  event,
  actor,
}: {
  event: TaskStatusChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) return null
  const oldStatus = TASK_STATUS_LABELS[event.old]
  const newStatus = TASK_STATUS_LABELS[event.new]
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> changed{" "}
        <span className="font-medium max-w-32 inline-block truncate align-bottom">
          {event.title}
        </span>{" "}
        status: {oldStatus} → {newStatus}
      </span>
    </div>
  )
}

export function TaskAssigneeChangedEvent({
  event,
  actor,
  userMap,
}: {
  event: TaskAssigneeChangedEventRead
  actor: FeedActor
  userMap: Record<string, User>
}) {
  const oldAssignee = event.old ? userMap[event.old] : null
  const newAssignee = event.new ? userMap[event.new] : null

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> {newAssignee ? "assigned" : "unassigned"}{" "}
        <span className="font-medium max-w-32 inline-block truncate align-bottom">
          {event.title}
        </span>{" "}
        {newAssignee ? (
          <>
            to <EventActor user={newAssignee} />
          </>
        ) : oldAssignee ? (
          <>
            from <EventActor user={oldAssignee} />
          </>
        ) : null}
      </span>
    </div>
  )
}

export function TaskPriorityChangedEvent({
  event,
  actor,
}: {
  event: TaskPriorityChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) return null
  const oldPriority = PRIORITIES[event.old]
  const newPriority = PRIORITIES[event.new]
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> changed{" "}
        <span className="font-medium max-w-32 inline-block truncate align-bottom">
          {event.title}
        </span>{" "}
        priority: {oldPriority.label} → {newPriority.label}
      </span>
    </div>
  )
}

export function DropdownValueChangedEvent({
  event,
  actor,
}: {
  event: DropdownValueChangedEventRead
  actor: FeedActor
}) {
  const oldLabel = event.old_option_label
  const newLabel = event.new_option_label

  if (oldLabel && newLabel) {
    return (
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={PencilIcon} />
        <span>
          <EventActor user={actor} /> changed {event.definition_name} from{" "}
          {oldLabel} to {newLabel}
        </span>
      </div>
    )
  }

  if (newLabel) {
    return (
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={PencilIcon} />
        <span>
          <EventActor user={actor} /> set {event.definition_name} to {newLabel}
        </span>
      </div>
    )
  }

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> cleared {event.definition_name}
        {oldLabel ? ` (was ${oldLabel})` : ""}
      </span>
    </div>
  )
}

export function TaskWorkflowChangedEvent({
  event,
  actor,
}: {
  event: TaskWorkflowChangedEventRead
  actor: FeedActor
}) {
  if (event.old === event.new) return null
  const hasOld = !!event.old
  const hasNew = !!event.new

  if (!hasOld && hasNew) {
    return (
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={PencilIcon} />
        <span>
          <EventActor user={actor} /> linked workflow to{" "}
          <span className="font-medium max-w-32 inline-block truncate align-bottom">
            {event.title}
          </span>
        </span>
      </div>
    )
  }

  if (hasOld && !hasNew) {
    return (
      <div className="flex items-center space-x-2 text-xs">
        <EventIcon icon={PencilIcon} />
        <span>
          <EventActor user={actor} /> removed workflow from{" "}
          <span className="font-medium max-w-32 inline-block truncate align-bottom">
            {event.title}
          </span>
        </span>
      </div>
    )
  }

  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> changed workflow on{" "}
        <span className="font-medium max-w-32 inline-block truncate align-bottom">
          {event.title}
        </span>
      </span>
    </div>
  )
}

// Tag events

function CaseRefLink({ caseRef }: { caseRef: CaseRef }) {
  const workspaceId = useWorkspaceId()
  return (
    <Link
      href={caseHref(workspaceId, caseRef.id)}
      className="font-medium hover:underline"
    >
      {caseRef.short_id}
    </Link>
  )
}

function CaseRefList({ caseRefs }: { caseRefs: CaseRef[] }) {
  const shown = caseRefs.slice(0, 3)
  return (
    <>
      {shown.map((caseRef, index) => (
        <Fragment key={caseRef.id}>
          {index > 0 && ", "}
          <CaseRefLink caseRef={caseRef} />
        </Fragment>
      ))}
      {caseRefs.length > shown.length &&
        ` and ${caseRefs.length - shown.length} more`}
    </>
  )
}

function ParentChangeDescription({ event }: { event: ParentChangedEventRead }) {
  if (event.new && event.old) {
    return (
      <>
        moved this case from <CaseRefLink caseRef={event.old} /> to{" "}
        <CaseRefLink caseRef={event.new} />
      </>
    )
  }
  if (event.new) {
    return (
      <>
        grouped this case under <CaseRefLink caseRef={event.new} />
      </>
    )
  }
  if (event.old) {
    return (
      <>
        removed this case from <CaseRefLink caseRef={event.old} />
      </>
    )
  }
  return <>removed this case from its parent</>
}

/** Activity row for a case being grouped under, moved to, or removed from a parent. */
export function ParentChangedEvent({
  event,
  actor,
}: {
  event: ParentChangedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={ListTreeIcon} />
      <span>
        <EventActor user={actor} /> <ParentChangeDescription event={event} />
      </span>
    </div>
  )
}

export function SubCasesAddedEvent({
  event,
  actor,
}: {
  event: SubCasesAddedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={ListTreeIcon} />
      <span>
        <EventActor user={actor} /> added sub-case
        {event.sub_cases.length === 1 ? " " : "s "}
        <CaseRefList caseRefs={event.sub_cases} />
      </span>
    </div>
  )
}

export function SubCasesRemovedEvent({
  event,
  actor,
}: {
  event: SubCasesRemovedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={ListTreeIcon} className="text-red-600 bg-red-50" />
      <span>
        <EventActor user={actor} /> removed sub-case
        {event.sub_cases.length === 1 ? " " : "s "}
        <CaseRefList caseRefs={event.sub_cases} />
      </span>
    </div>
  )
}

export function TagAddedEvent({
  event,
  actor,
}: {
  event: TagAddedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TagIcon} />
      <span>
        <EventActor user={actor} /> added tag{" "}
        <span className="font-medium">{event.tag_name}</span>
      </span>
    </div>
  )
}

export function TagRemovedEvent({
  event,
  actor,
}: {
  event: TagRemovedEventRead
  actor: FeedActor
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={TagIcon} className="text-red-600 bg-red-50" />
      <span>
        <EventActor user={actor} /> removed tag{" "}
        <span className="font-medium">{event.tag_name}</span>
      </span>
    </div>
  )
}
