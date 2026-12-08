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
  ActorVia,
  EventActor,
  getFeedActor,
  getOnBehalfOf,
  WorkflowLink,
} from "@/components/audit/change-actor"
import { HistoryPagesView } from "@/components/audit/history-pages"
import { EventIcon } from "@/components/cases/cases-feed-event"
import { getExecutionStatusIcon } from "@/components/executions/nav"
import { InlineDotSeparator } from "@/components/separator"
import { RUN_STATUS_OPTIONS } from "@/components/triggers/trigger-runs"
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

/** The changes an update made: old and new settings, and action refs. */
function WorkflowUpdateDetails({ event }: { event: WorkflowUpdatedActivity }) {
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
    <ul className="ml-6 mt-1 space-y-0.5 text-xs text-muted-foreground">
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
    </ul>
  )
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

  let icon: LucideIcon
  let content: React.ReactNode
  switch (event.type) {
    case "workflow_created":
      icon = PlusIcon
      content = <>{actor} created the workflow</>
      break
    case "workflow_updated":
      icon = PencilIcon
      content = <>{actor} updated the workflow</>
      break
    case "workflow_published":
      icon = GitCommitHorizontalIcon
      content = (
        <>
          {actor} published version {event.version}
        </>
      )
      break
    case "workflow_deleted":
      icon = Trash2Icon
      content = (
        <>
          {actor} deleted the workflow{" "}
          <span className="font-medium">{event.title}</span>
        </>
      )
      break
    case "run_viewed":
      icon = EyeIcon
      content = (
        <>
          {actor} viewed a{" "}
          <WorkflowLink wfExecId={event.wf_exec_id}>
            <span className="font-medium">run</span>
          </WorkflowLink>
        </>
      )
      break
    case "run_started": {
      const status = event.status
      icon = PlayIcon
      content = (
        <>
          {event.actor?.actor_type === "user" ? <>{actor} started a </> : "A "}
          <WorkflowLink wfExecId={event.wf_exec_id}>
            <span className="font-medium">run</span>
          </WorkflowLink>{" "}
          <span className="text-muted-foreground">
            via{" "}
            {(
              TRIGGER_LABELS[event.trigger_type] ?? event.trigger_type
            ).toLowerCase()}
          </span>
          {status && (
            <span className="ml-1 inline-flex items-center gap-1 align-middle text-muted-foreground">
              {getExecutionStatusIcon(status, "size-3.5")}
              {RUN_STATUS_LABELS.get(status) ?? status.toLowerCase()}
            </span>
          )}
        </>
      )
      break
    }
    default: {
      // Generated discriminants are optional, so only `undefined` may remain.
      const _exhaustive: undefined = event.type
      return null
    }
  }

  return (
    <div className="relative">
      <div className="flex items-center space-x-1">
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={icon} />
          <span>{content}</span>
        </div>
        <InlineDotSeparator />
        <div className="flex items-center gap-1 text-xs text-muted-foreground">
          <span>{TIME_FORMATTER.format(new Date(event.created_at))}</span>
          {onBehalfOf && (
            <span>
              for <EventActor user={onBehalfOf} />
            </span>
          )}
          {event.actor && <ActorVia actor={event.actor} />}
        </div>
      </div>
      {event.type === "workflow_updated" && (
        <WorkflowUpdateDetails event={event} />
      )}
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
