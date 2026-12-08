"use client"

import type { LucideIcon } from "lucide-react"
import {
  EyeIcon,
  GitCommitHorizontalIcon,
  PencilIcon,
  PlayIcon,
  PlusIcon,
  Trash2Icon,
} from "lucide-react"
import { useMemo } from "react"
import {
  type WorkflowActivityPage,
  type WorkflowScheduleChange,
  type WorkflowSettingsChange,
  type WorkflowUpdatedActivity,
  workflowsGetWorkflowActivity,
} from "@/client"
import {
  EventActor,
  getFeedActor,
  getOnBehalfOf,
  WorkflowLink,
} from "@/components/audit/change-actor"
import { HistoryPagesView } from "@/components/audit/history-pages"
import { EventIcon } from "@/components/cases/cases-feed-event"
import { getExecutionStatusIcon } from "@/components/executions/nav"
import { RUN_STATUS_OPTIONS } from "@/components/triggers/trigger-runs"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { TRIGGER_LABELS } from "@/components/workflow-runs/workflow-run-item"
import { useHistoryPages } from "@/hooks/use-history-pages"
import type { User } from "@/lib/auth"
import { formatChangeValue } from "@/lib/change-values"
import { useWorkspaceId } from "@/providers/workspace-id"

type WorkflowActivityEvent = WorkflowActivityPage["items"][number]

const RUN_STATUS_LABELS = new Map(
  RUN_STATUS_OPTIONS.map(({ value, label }) => [value, label])
)

const TIME_FORMATTER = new Intl.DateTimeFormat(undefined, {
  hour: "numeric",
  minute: "2-digit",
})

const DATE_HEADER_FORMATTER = new Intl.DateTimeFormat(undefined, {
  weekday: "long",
  month: "long",
  day: "numeric",
  year: "numeric",
})

const PAGE_SIZE = 50

function formatFieldName(field: string): string {
  return field.replace(/_/g, " ")
}

/** A schedule's settings as "every PT1H" or "cron 0 9 * * *". */
function describeSchedule(settings: { [key: string]: unknown }): string {
  if (settings.cron) {
    return `cron ${formatChangeValue(settings.cron)}`
  }
  if (settings.every) {
    return `every ${formatChangeValue(settings.every)}`
  }
  return "schedule"
}

function SettingLines({
  label,
  change,
}: {
  label?: string
  change: WorkflowSettingsChange
}) {
  return (
    <>
      {Object.keys(change.new).map((key) => (
        <li key={key}>
          {label ? `${label} ` : ""}
          {formatFieldName(key)}: {formatChangeValue(change.old[key])} →{" "}
          {formatChangeValue(change.new[key])}
        </li>
      ))}
    </>
  )
}

function ScheduleLine({ change }: { change: WorkflowScheduleChange }) {
  if (!change.old && change.new) {
    return <li>Added schedule: {describeSchedule(change.new)}</li>
  }
  if (change.old && !change.new) {
    return <li>Removed schedule: {describeSchedule(change.old)}</li>
  }
  return (
    <SettingLines
      label="Schedule"
      change={{ old: change.old ?? {}, new: change.new ?? {} }}
    />
  )
}

/** The changes an update made, one list item each: old and new settings, and action refs. */
function WorkflowUpdateLines({ event }: { event: WorkflowUpdatedActivity }) {
  const { metadata, definition, schedules, case_trigger } = event
  const definitionLines = definition
    ? [
        { label: "Added actions", values: definition.actions_added },
        { label: "Edited actions", values: definition.actions_edited },
        { label: "Removed actions", values: definition.actions_removed },
        {
          label: "Changed definition",
          values: definition.settings?.map(formatFieldName),
        },
      ]
    : []
  return (
    <>
      {metadata && <SettingLines change={metadata} />}
      {definitionLines.map(({ label, values }) =>
        values?.length ? (
          <li key={label}>
            {label}: {values.join(", ")}
          </li>
        ) : null
      )}
      {schedules?.map((change) => (
        <ScheduleLine key={change.schedule_id} change={change} />
      ))}
      {case_trigger && (
        <SettingLines label="Case trigger" change={case_trigger} />
      )}
    </>
  )
}

function runLink(wfExecId: string) {
  return (
    <WorkflowLink wfExecId={wfExecId}>
      <span className="font-medium">run</span>
    </WorkflowLink>
  )
}

/** The details of an event, one list item each, or none for a bare event. */
function eventDetails(
  event: WorkflowActivityEvent,
  onBehalfOf: User | null
): React.ReactNode[] {
  const details: React.ReactNode[] = []
  if (onBehalfOf) {
    details.push(
      <li key="for">
        On behalf of{" "}
        <span className="font-medium text-foreground">
          {onBehalfOf.getDisplayName()}
        </span>
      </li>
    )
  }
  if (event.actor?.via === "workflow") {
    details.push(
      <li key="via">
        Via{" "}
        <WorkflowLink wfExecId={event.actor.wf_exec_id}>
          <span className="font-medium text-foreground">
            {event.actor.wf_title ?? "a workflow"}
          </span>
        </WorkflowLink>
      </li>
    )
  }
  if (event.type === "run_started") {
    details.push(
      <li key="trigger">
        Trigger: {TRIGGER_LABELS[event.trigger_type] ?? event.trigger_type}
      </li>
    )
    if (event.status) {
      details.push(
        <li key="status" className="flex items-center gap-1">
          Status: {getExecutionStatusIcon(event.status, "size-3.5")}
          {RUN_STATUS_LABELS.get(event.status) ?? event.status.toLowerCase()}
        </li>
      )
    }
  }
  if (event.type === "workflow_updated") {
    details.push(<WorkflowUpdateLines key="changes" event={event} />)
  }
  return details
}

function WorkflowActivityItem({
  event,
  users,
}: {
  event: WorkflowActivityEvent
  users: Record<string, User>
}) {
  const actor = event.actor ? (
    <EventActor user={getFeedActor(event.actor, users)} />
  ) : (
    <span className="font-medium">Unknown</span>
  )
  const onBehalfOf = event.actor ? getOnBehalfOf(event.actor, users) : null
  // The actor leads, outside the hover target: a person's name has its own card.
  let subject: React.ReactNode = actor
  let icon: LucideIcon
  let verb: React.ReactNode
  switch (event.type) {
    case "workflow_created":
      icon = PlusIcon
      verb = "created the workflow"
      break
    case "workflow_updated":
      icon = PencilIcon
      verb = "updated the workflow"
      break
    case "workflow_published":
      icon = GitCommitHorizontalIcon
      verb = `published version ${event.version}`
      break
    case "workflow_deleted":
      icon = Trash2Icon
      verb = (
        <>
          deleted the workflow{" "}
          <span className="font-medium">{event.title}</span>
        </>
      )
      break
    case "run_viewed":
      icon = EyeIcon
      verb = <>viewed a {runLink(event.wf_exec_id)}</>
      break
    case "run_started":
      icon = PlayIcon
      if (event.actor?.actor_type === "user") {
        verb = <>started a {runLink(event.wf_exec_id)}</>
      } else {
        subject = null
        verb = <>A {runLink(event.wf_exec_id)} started</>
      }
      break
    default: {
      // Generated discriminants are optional, so only `undefined` may remain.
      const _exhaustive: undefined = event.type
      return null
    }
  }

  const details = eventDetails(event, onBehalfOf)
  const summary = (
    <span>
      {verb}
      <span className="text-muted-foreground">
        {" · "}
        {TIME_FORMATTER.format(new Date(event.created_at))}
      </span>
    </span>
  )
  return (
    <div className="flex items-start gap-2 text-xs">
      <EventIcon icon={icon} />
      <span className="min-w-0 leading-5">
        {subject && <>{subject} </>}
        {details.length > 0 ? (
          <HoverCard openDelay={150} closeDelay={100}>
            <HoverCardTrigger asChild>
              {/* Focusable, so the card also opens from the keyboard. */}
              <span
                tabIndex={0}
                className="cursor-default underline decoration-muted-foreground/40 decoration-dotted underline-offset-2"
              >
                {summary}
              </span>
            </HoverCardTrigger>
            <HoverCardContent
              side="top"
              align="start"
              className="w-auto max-w-sm p-3"
            >
              <ul className="space-y-1 break-words text-xs text-muted-foreground">
                {details}
              </ul>
            </HoverCardContent>
          </HoverCard>
        ) : (
          summary
        )}
      </span>
    </div>
  )
}

function groupEventsByDate(events: readonly WorkflowActivityEvent[]) {
  const groups = new Map<string, WorkflowActivityEvent[]>()
  for (const event of events) {
    const date = new Date(event.created_at).toDateString()
    const group = groups.get(date)
    if (group) {
      group.push(event)
    } else {
      groups.set(date, [event])
    }
  }
  return Array.from(groups.entries()).map(([date, dateEvents]) => ({
    date: new Date(date),
    events: dateEvents,
  }))
}

/**
 * Workflow activity from the last 7 days, laid out like the case activity
 * feed: grouped by day with one line per event, newest first.
 */
export function WorkflowActivityFeed({ workflowId }: { workflowId: string }) {
  const workspaceId = useWorkspaceId()
  const history = useHistoryPages<WorkflowActivityEvent>({
    queryKey: ["workflow-activity", workspaceId, workflowId],
    fetchPage: (cursor) =>
      workflowsGetWorkflowActivity({
        workspaceId,
        workflowId,
        limit: PAGE_SIZE,
        cursor,
      }),
    enabled: Boolean(workspaceId && workflowId),
  })
  const groupedEvents = useMemo(
    () => groupEventsByDate(history.items),
    [history.items]
  )

  return (
    <HistoryPagesView history={history} empty="No activity in the last 7 days.">
      <div className="space-y-4">
        {groupedEvents.map(({ date, events: dateEvents }) => (
          <div key={date.toISOString()} className="space-y-2">
            <div className="sticky top-0 z-10 -mt-2 bg-background py-2">
              <div className="text-sm font-medium">
                {DATE_HEADER_FORMATTER.format(date)}
              </div>
            </div>
            <div className="relative">
              <div
                className="absolute inset-y-0 left-2 w-px bg-border"
                aria-hidden="true"
              />
              <div className="space-y-2">
                {dateEvents.map((event, index) => (
                  <WorkflowActivityItem
                    key={`${event.type}-${event.created_at}-${index}`}
                    event={event}
                    users={history.users}
                  />
                ))}
              </div>
            </div>
          </div>
        ))}
      </div>
    </HistoryPagesView>
  )
}
