"use client"

import type { LucideIcon } from "lucide-react"
import {
  AlertCircle,
  Clock,
  EyeIcon,
  GitCommitHorizontalIcon,
  PencilIcon,
  PlayIcon,
  PlusIcon,
  Trash2Icon,
} from "lucide-react"
import Link from "next/link"
import { useMemo } from "react"
import type {
  WorkflowActivityPage,
  WorkflowScheduleChange,
  WorkflowSettingsChange,
  WorkflowUpdatedActivity,
} from "@/client"
import {
  ActorVia,
  EventActor,
  getFeedActor,
  getOnBehalfOf,
  usersById,
} from "@/components/audit/change-actor"
import { EventIcon } from "@/components/cases/cases-feed-event"
import { getExecutionStatusIcon } from "@/components/executions/nav"
import { InlineDotSeparator } from "@/components/separator"
import { RUN_STATUS_OPTIONS } from "@/components/triggers/trigger-runs"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Skeleton } from "@/components/ui/skeleton"
import { useWorkflowActivity } from "@/hooks/use-workflow-activity"
import type { User } from "@/lib/auth"
import {
  getWorkflowExecutionUrl,
  executionId as parseExecutionId,
} from "@/lib/event-history"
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

const MAX_VALUE_LENGTH = 80

function formatFieldName(field: string): string {
  return field.replace(/_/g, " ")
}

/** A stored setting value as short text. */
function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") {
    return "none"
  }
  let text: string
  if (typeof value === "string") {
    text = value
  } else if (
    Array.isArray(value) &&
    value.every((item) => typeof item === "string")
  ) {
    text = value.length > 0 ? value.join(", ") : "none"
  } else {
    text = JSON.stringify(value)
  }
  return text.length > MAX_VALUE_LENGTH
    ? `${text.slice(0, MAX_VALUE_LENGTH)}…`
    : text
}

/** A schedule's settings as "every PT1H" or "cron 0 9 * * *". */
function describeSchedule(settings: { [key: string]: unknown }): string {
  if (settings.cron) {
    return `cron ${formatValue(settings.cron)}`
  }
  if (settings.every) {
    return `every ${formatValue(settings.every)}`
  }
  return "schedule"
}

function RunLink({ wfExecId }: { wfExecId: string }) {
  const workspaceId = useWorkspaceId()
  const { wf, exec } = parseExecutionId(wfExecId)
  return (
    <Link
      href={getWorkflowExecutionUrl("", workspaceId, wf, exec)}
      className="font-medium hover:underline"
    >
      run
    </Link>
  )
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
          {formatFieldName(key)}: {formatValue(change.old[key])} →{" "}
          {formatValue(change.new[key])}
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
  return (
    <ul className="ml-6 mt-1 space-y-0.5 text-xs text-muted-foreground">
      {metadata && <SettingLines change={metadata} />}
      {definition && definition.actions_added?.length ? (
        <li>Added actions: {definition.actions_added.join(", ")}</li>
      ) : null}
      {definition && definition.actions_edited?.length ? (
        <li>Edited actions: {definition.actions_edited.join(", ")}</li>
      ) : null}
      {definition && definition.actions_removed?.length ? (
        <li>Removed actions: {definition.actions_removed.join(", ")}</li>
      ) : null}
      {definition && definition.settings?.length ? (
        <li>
          Changed definition:{" "}
          {definition.settings.map(formatFieldName).join(", ")}
        </li>
      ) : null}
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
          {actor} viewed a <RunLink wfExecId={event.wf_exec_id} />
        </>
      )
      break
    case "run_started": {
      const status = event.status
      icon = PlayIcon
      content = (
        <>
          {event.actor?.actor_type === "user" ? <>{actor} started a </> : "A "}
          <RunLink wfExecId={event.wf_exec_id} />{" "}
          <span className="text-muted-foreground">
            via {formatFieldName(event.trigger_type)}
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

function groupEventsByDate(events: WorkflowActivityEvent[]) {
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

function loadMoreLabel(isFetching: boolean, hasError: boolean): string {
  if (isFetching) {
    return "Loading..."
  }
  return hasError ? "More activity could not be loaded. Retry" : "Load more"
}

/**
 * Workflow activity from the last 7 days, laid out like the case activity
 * feed: grouped by day with one line per event, newest first.
 */
export function WorkflowActivityFeed({ workflowId }: { workflowId: string }) {
  const {
    activityItems,
    activityUsers,
    activityIsLoading,
    activityError,
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  } = useWorkflowActivity(workflowId)
  const users = useMemo(() => usersById(activityUsers ?? []), [activityUsers])

  const groupedEvents = useMemo(
    () => groupEventsByDate(activityItems ?? []),
    [activityItems]
  )

  if (activityIsLoading) {
    return (
      <div className="space-y-4">
        {Array.from({ length: 3 }).map((_, i) => (
          <div key={i} className="space-y-2">
            <Skeleton className="h-6 w-full" />
            <Skeleton className="h-4 w-3/4" />
          </div>
        ))}
      </div>
    )
  }

  // A failed later page keeps the loaded pages and its Load more retry.
  if (activityError && activityItems === undefined) {
    return (
      <div className="flex items-center justify-center p-8">
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <AlertCircle className="size-4" />
          <span>Failed to load activity</span>
        </div>
      </div>
    )
  }

  if (groupedEvents.length === 0) {
    return (
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Clock className="size-6" />
          </EmptyMedia>
          <EmptyTitle>No activity in the last 7 days</EmptyTitle>
          <EmptyDescription>
            Edits, publishes, deletes, runs and run views will appear here.
          </EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }

  return (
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
                  users={users}
                />
              ))}
            </div>
          </div>
        </div>
      ))}
      {hasNextPage && (
        <Button
          variant="outline"
          size="sm"
          className="h-7"
          disabled={isFetchingNextPage}
          onClick={fetchNextPage}
        >
          {loadMoreLabel(isFetchingNextPage, isFetchNextPageError)}
        </Button>
      )}
    </div>
  )
}
