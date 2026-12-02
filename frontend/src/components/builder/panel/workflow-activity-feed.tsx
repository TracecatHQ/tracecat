"use client"

import {
  AlertCircle,
  Clock,
  EyeIcon,
  GitCommitHorizontalIcon,
  PencilIcon,
  PlayIcon,
  PlusIcon,
} from "lucide-react"
import Link from "next/link"
import { useMemo } from "react"
import type {
  RunStartedActivity,
  RunViewedActivity,
  WorkflowActivity,
} from "@/client"
import { EventActor, EventIcon } from "@/components/cases/cases-feed-event"
import { InlineDotSeparator } from "@/components/separator"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Skeleton } from "@/components/ui/skeleton"
import { useWorkflowActivity } from "@/hooks/use-workflow-activity"
import { SYSTEM_USER, User } from "@/lib/auth"
import { executionId as parseExecutionId } from "@/lib/event-history"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

type WorkflowActivityEvent = WorkflowActivity["events"][number]

const RUN_STATUS_LABELS: Record<string, string> = {
  RUNNING: "Running",
  COMPLETED: "Completed",
  FAILED: "Failed",
  CANCELED: "Canceled",
  TERMINATED: "Terminated",
  CONTINUED_AS_NEW: "Continued as new",
  TIMED_OUT: "Timed out",
}

const FAILED_RUN_STATUSES = new Set(["FAILED", "TERMINATED", "TIMED_OUT"])

function formatFieldName(field: string): string {
  return field.replace(/_/g, " ")
}

function formatTime(createdAt: string): string {
  return new Date(createdAt).toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
  })
}

function RunLink({ wfExecId, label }: { wfExecId: string; label: string }) {
  const workspaceId = useWorkspaceId()
  const { wf, exec } = parseExecutionId(wfExecId)
  return (
    <Link
      href={`/workspaces/${encodeURIComponent(workspaceId)}/workflows/${encodeURIComponent(wf)}/executions/${encodeURIComponent(exec)}`}
      className="font-medium hover:underline"
    >
      {label}
    </Link>
  )
}

function RunStartedEvent({
  event,
  actor,
}: {
  event: RunStartedActivity
  actor: User | null
}) {
  const status = event.status ?? undefined
  const trigger = formatFieldName(event.trigger_type)
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={PlayIcon} />
      <span>
        {actor ? (
          <>
            <EventActor user={actor} /> started a{" "}
          </>
        ) : (
          "A "
        )}
        <RunLink wfExecId={event.wf_exec_id} label="run" />{" "}
        <span className="text-muted-foreground">via {trigger}</span>
        {status && (
          <span
            className={cn(
              "ml-1",
              FAILED_RUN_STATUSES.has(status)
                ? "text-destructive"
                : "text-muted-foreground"
            )}
          >
            ({RUN_STATUS_LABELS[status] ?? status.toLowerCase()})
          </span>
        )}
      </span>
    </div>
  )
}

function RunViewedEvent({
  event,
  actor,
}: {
  event: RunViewedActivity
  actor: User
}) {
  return (
    <div className="flex items-center space-x-2 text-xs">
      <EventIcon icon={EyeIcon} />
      <span>
        <EventActor user={actor} /> viewed a{" "}
        <RunLink wfExecId={event.wf_exec_id} label="run" />
      </span>
    </div>
  )
}

function WorkflowActivityItem({
  event,
  users,
}: {
  event: WorkflowActivityEvent
  users: Record<string, User>
}) {
  const knownActor = event.user_id ? users[event.user_id] : undefined
  const actor = knownActor ?? SYSTEM_USER

  let body: React.ReactNode
  switch (event.type) {
    case "workflow_created":
      body = (
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={PlusIcon} />
          <span>
            <EventActor user={actor} /> created the workflow
          </span>
        </div>
      )
      break
    case "workflow_updated": {
      const fields = (event.changed_fields ?? []).map(formatFieldName)
      body = (
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={PencilIcon} />
          <span>
            <EventActor user={actor} /> updated{" "}
            {fields.length > 0 ? fields.join(", ") : "the workflow"}
          </span>
        </div>
      )
      break
    }
    case "workflow_published":
      body = (
        <div className="flex items-center space-x-2 text-xs">
          <EventIcon icon={GitCommitHorizontalIcon} />
          <span>
            <EventActor user={actor} /> published{" "}
            {event.version != null
              ? `version ${event.version}`
              : "the workflow"}
          </span>
        </div>
      )
      break
    case "run_viewed":
      body = <RunViewedEvent event={event} actor={actor} />
      break
    case "run_started":
      body = <RunStartedEvent event={event} actor={knownActor ?? null} />
      break
    default:
      return null
  }

  return (
    <div className="relative">
      <div className="flex items-center space-x-1">
        {body}
        <InlineDotSeparator />
        <span className="text-xs text-muted-foreground">
          {formatTime(event.created_at)}
        </span>
      </div>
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

/**
 * Workflow activity from the last 7 days, laid out like the case activity
 * feed: grouped by day with one line per event, newest first.
 */
export function WorkflowActivityFeed({ workflowId }: { workflowId: string }) {
  const { activity, activityIsLoading, activityError } =
    useWorkflowActivity(workflowId)
  const users = useMemo(() => {
    const byId: Record<string, User> = {}
    for (const userRead of activity?.users ?? []) {
      byId[userRead.id] = new User(userRead)
    }
    return byId
  }, [activity])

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

  if (activityError) {
    return (
      <div className="flex items-center justify-center p-8">
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <AlertCircle className="size-4" />
          <span>Failed to load activity</span>
        </div>
      </div>
    )
  }

  const events = activity?.events ?? []
  if (events.length === 0) {
    return (
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Clock className="size-6" />
          </EmptyMedia>
          <EmptyTitle>No activity in the last 7 days</EmptyTitle>
          <EmptyDescription>
            Edits, publishes, runs and run views will appear here.
          </EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }

  return (
    <div className="space-y-4">
      {groupEventsByDate(events).map(({ date, events: dateEvents }) => (
        <div key={date.toISOString()} className="space-y-2">
          <div className="sticky top-0 z-10 -mt-2 bg-background py-2">
            <div className="text-sm font-medium">
              {date.toLocaleDateString(undefined, {
                weekday: "long",
                month: "long",
                day: "numeric",
                year: "numeric",
              })}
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
      {activity?.runs_truncated && (
        <p className="text-xs text-muted-foreground">
          Showing the most recent runs only.
        </p>
      )}
    </div>
  )
}
