import { PencilIcon, TimerIcon, TrashIcon } from "lucide-react"
import { Fragment, type ReactNode } from "react"
import type {
  CaseDeletedEventRead,
  CaseDurationSnapshot,
  DescriptionChangedEventRead,
  DurationChangedEventRead,
  TaskUpdatedEventRead,
} from "@/client"
import { EventActor, type FeedActor } from "@/components/audit/change-actor"
import { EventIcon } from "@/components/cases/cases-feed-event"
import { InlineDotSeparator } from "@/components/separator"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { formatChangeValue } from "@/lib/change-values"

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
  // The text is in the case's versions, not the event.
  const verb = event.restored_from_version_id
    ? "restored an earlier description"
    : "changed the description"
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PencilIcon} />
      <span>
        <EventActor user={actor} /> {verb}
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
          <span tabIndex={0} className="cursor-default hover:underline">
            {children}
          </span>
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
