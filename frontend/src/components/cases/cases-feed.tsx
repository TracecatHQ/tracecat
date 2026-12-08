"use client"

import {
  AlertCircle,
  Clock,
  Link2,
  PlayIcon,
  PlusIcon,
  Unlink2,
} from "lucide-react"
import { useMemo, useState } from "react"
import type { CaseEventRead, CaseFieldRead } from "@/client"
import {
  ActorVia,
  EventActor,
  getFeedActor,
  getOnBehalfOf,
  isOverrideEvent,
  OverriddenByBadge,
  usersById,
  WorkflowLink,
} from "@/components/audit/change-actor"
import {
  CaseDeletedEvent,
  DescriptionChangedEvent,
  DurationChangedEvent,
  TaskUpdatedEvent,
} from "@/components/cases/cases-feed-change-events"
import {
  AssigneeChangedEvent,
  AttachmentCreatedEvent,
  AttachmentDeletedEvent,
  CaseClosedEvent,
  CaseReopenedEvent,
  CaseUpdatedEvent,
  CaseViewedEvent,
  CommentCreatedEvent,
  CommentDeletedEvent,
  CommentReplyCreatedEvent,
  CommentReplyDeletedEvent,
  CommentReplyUpdatedEvent,
  CommentUpdatedEvent,
  DropdownValueChangedEvent,
  EventIcon,
  FieldsChangedEvent,
  ParentChangedEvent,
  PayloadChangedEvent,
  PriorityChangedEvent,
  SeverityChangedEvent,
  StatusChangedEvent,
  SubCasesAddedEvent,
  SubCasesRemovedEvent,
  TagAddedEvent,
  TagRemovedEvent,
  TaskAssigneeChangedEvent,
  TaskCreatedEvent,
  TaskDeletedEvent,
  TaskPriorityChangedEvent,
  TaskStatusChangedEvent,
  TaskWorkflowChangedEvent,
  VerdictChangedEvent,
} from "@/components/cases/cases-feed-event"
import { CreatedAtTimestamp } from "@/components/timestamps"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import { Switch } from "@/components/ui/switch"
import type { User } from "@/lib/auth"
import { createCaseFieldDisplayNameMap } from "@/lib/case-field-display"
import { useCaseEvents } from "@/lib/hooks"

import { InlineDotSeparator } from "../separator"

const HANDLED_FEED_EVENT_TYPES = new Set([
  "case_created",
  "case_closed",
  "case_reopened",
  "case_viewed",
  "case_updated",
  "status_changed",
  "priority_changed",
  "severity_changed",
  "verdict_changed",
  "fields_changed",
  "assignee_changed",
  "task_created",
  "task_deleted",
  "task_status_changed",
  "task_priority_changed",
  "task_workflow_changed",
  "task_assignee_changed",
  "attachment_created",
  "attachment_deleted",
  "payload_changed",
  "comment_created",
  "comment_reply_created",
  "comment_updated",
  "comment_reply_updated",
  "comment_deleted",
  "comment_reply_deleted",
  "dropdown_value_changed",
  "table_row_linked",
  "table_row_unlinked",
  "tag_added",
  "tag_removed",
  "parent_changed",
  "sub_cases_added",
  "sub_cases_removed",
  "case_deleted",
  "description_changed",
  "task_updated",
  "duration_changed",
  "response_action_run",
  "response_action_pre_check",
  "response_action_post_check",
  "response_action_revert",
])

const RESPONSE_ACTIVITY_LABELS = {
  response_action_run: "response run",
  response_action_pre_check: "pre-response check",
  response_action_post_check: "post-response check",
  response_action_revert: "revert run",
}

const RESPONSE_OUTCOMES = {
  succeeded: "succeeded",
  failed: "failed",
  canceled: "canceled",
  terminated: "terminated",
  timed_out: "timed out",
  start_unconfirmed: "start could not be confirmed",
}

function CaseFeedEvent({
  event,
  users,
  caseFieldDisplayNameById,
  unstartedResponseExecutions,
}: {
  event: CaseEventRead
  users: Record<string, User>
  caseFieldDisplayNameById: ReadonlyMap<string, string>
  unstartedResponseExecutions: ReadonlySet<string>
}) {
  const actor = getFeedActor(event.actor, users)
  const onBehalfOf = getOnBehalfOf(event.actor, users)

  return (
    <div className="relative">
      <div className="flex items-center space-x-1">
        {/* Status events */}
        {event.type === "status_changed" && (
          <StatusChangedEvent event={event} actor={actor} />
        )}

        {/* Priority events */}
        {event.type === "priority_changed" && (
          <PriorityChangedEvent event={event} actor={actor} />
        )}

        {/* Severity events */}
        {event.type === "severity_changed" && (
          <SeverityChangedEvent event={event} actor={actor} />
        )}

        {/* Verdict events */}
        {event.type === "verdict_changed" && (
          <VerdictChangedEvent event={event} actor={actor} />
        )}
        {/* Case field events */}
        {event.type === "fields_changed" && (
          <FieldsChangedEvent
            event={event}
            actor={actor}
            caseFieldDisplayNameById={caseFieldDisplayNameById}
          />
        )}

        {/* Case events */}
        {event.type === "case_created" && (
          <div className="flex items-center space-x-2 text-xs">
            <EventIcon icon={PlusIcon} />
            <span>
              <EventActor user={actor} /> created the case
            </span>
          </div>
        )}

        {event.type === "case_closed" && (
          <CaseClosedEvent event={event} actor={actor} />
        )}

        {event.type === "case_reopened" && (
          <CaseReopenedEvent event={event} actor={actor} />
        )}

        {event.type === "case_viewed" && (
          <CaseViewedEvent event={event} actor={actor} />
        )}

        {/* Case updated events */}
        {event.type === "case_updated" && (
          <CaseUpdatedEvent event={event} actor={actor} />
        )}

        {event.type === "description_changed" && (
          <DescriptionChangedEvent event={event} actor={actor} />
        )}

        {event.type === "case_deleted" && (
          <CaseDeletedEvent event={event} actor={actor} />
        )}

        {event.type === "duration_changed" && (
          <DurationChangedEvent event={event} actor={actor} />
        )}

        {/* Assignee events */}
        {event.type === "assignee_changed" && (
          <AssigneeChangedEvent event={event} actor={actor} userMap={users} />
        )}

        {/* Task events */}
        {event.type === "task_created" && (
          <TaskCreatedEvent event={event} actor={actor} />
        )}
        {event.type === "task_deleted" && (
          <TaskDeletedEvent event={event} actor={actor} />
        )}
        {event.type === "task_status_changed" && (
          <TaskStatusChangedEvent event={event} actor={actor} />
        )}
        {event.type === "task_priority_changed" && (
          <TaskPriorityChangedEvent event={event} actor={actor} />
        )}
        {event.type === "task_workflow_changed" && (
          <TaskWorkflowChangedEvent event={event} actor={actor} />
        )}
        {event.type === "task_updated" && (
          <TaskUpdatedEvent event={event} actor={actor} />
        )}
        {event.type === "task_assignee_changed" && (
          <TaskAssigneeChangedEvent
            event={event}
            actor={actor}
            userMap={users}
          />
        )}

        {/* Attachment events */}
        {event.type === "attachment_created" && (
          <AttachmentCreatedEvent event={event} actor={actor} />
        )}

        {event.type === "attachment_deleted" && (
          <AttachmentDeletedEvent event={event} actor={actor} />
        )}

        {event.type === "payload_changed" && (
          <PayloadChangedEvent event={event} actor={actor} />
        )}

        {event.type === "comment_created" && (
          <CommentCreatedEvent event={event} actor={actor} />
        )}

        {event.type === "comment_reply_created" && (
          <CommentReplyCreatedEvent event={event} actor={actor} />
        )}

        {event.type === "comment_updated" && (
          <CommentUpdatedEvent event={event} actor={actor} />
        )}

        {event.type === "comment_reply_updated" && (
          <CommentReplyUpdatedEvent event={event} actor={actor} />
        )}

        {event.type === "comment_deleted" && (
          <CommentDeletedEvent event={event} actor={actor} userMap={users} />
        )}

        {event.type === "comment_reply_deleted" && (
          <CommentReplyDeletedEvent
            event={event}
            actor={actor}
            userMap={users}
          />
        )}

        {event.type === "dropdown_value_changed" && (
          <DropdownValueChangedEvent event={event} actor={actor} />
        )}

        {(event.type as string) === "table_row_linked" && (
          <div className="flex items-center space-x-2 text-xs">
            <EventIcon icon={Link2} />
            <span>
              <EventActor user={actor} /> linked a row from{" "}
              {(event as { table_name?: string }).table_name || "a table"}
            </span>
          </div>
        )}

        {(event.type as string) === "table_row_unlinked" && (
          <div className="flex items-center space-x-2 text-xs">
            <EventIcon icon={Unlink2} />
            <span>
              <EventActor user={actor} /> unlinked a row from{" "}
              {(event as { table_name?: string }).table_name || "a table"}
            </span>
          </div>
        )}

        {event.type === "tag_added" && (
          <TagAddedEvent event={event} actor={actor} />
        )}

        {event.type === "tag_removed" && (
          <TagRemovedEvent event={event} actor={actor} />
        )}

        {event.type === "parent_changed" && (
          <ParentChangedEvent event={event} actor={actor} />
        )}

        {event.type === "sub_cases_added" && (
          <SubCasesAddedEvent event={event} actor={actor} />
        )}

        {event.type === "sub_cases_removed" && (
          <SubCasesRemovedEvent event={event} actor={actor} />
        )}

        {(event.type === "response_action_run" ||
          event.type === "response_action_pre_check" ||
          event.type === "response_action_post_check" ||
          event.type === "response_action_revert") && (
          <div className="flex items-center space-x-2 text-xs">
            <EventIcon icon={PlayIcon} />
            <span>
              <EventActor user={actor} /> dispatched a{" "}
              <WorkflowLink
                wfExecId={
                  unstartedResponseExecutions.has(event.execution_id)
                    ? null
                    : event.execution_id
                }
              >
                {RESPONSE_ACTIVITY_LABELS[event.type]}
              </WorkflowLink>
              {event.outcome && ` · ${RESPONSE_OUTCOMES[event.outcome]}`}
            </span>
          </div>
        )}

        {event.type && !HANDLED_FEED_EVENT_TYPES.has(event.type) && (
          <div className="flex items-center space-x-2 text-xs">
            <EventIcon icon={PlusIcon} />
            <span>
              <EventActor user={actor} /> {event.type.replace(/_/g, " ")}
            </span>
          </div>
        )}
        {/* Add a dot separator */}
        <InlineDotSeparator />
        <div className="flex items-center gap-1 text-xs text-muted-foreground">
          <CreatedAtTimestamp createdAt={event.created_at} />
          {onBehalfOf && (
            <span>
              for <EventActor user={onBehalfOf} />
            </span>
          )}
          <ActorVia actor={event.actor} />
        </div>
        {event.overridden_by && (
          <OverriddenByBadge overriddenBy={event.overridden_by} users={users} />
        )}
      </div>
    </div>
  )
}

// Group events by date for better organization
function groupEventsByDate(events: CaseEventRead[]) {
  if (!events || events.length === 0) return []

  const grouped = events.reduce(
    (grouped: Record<string, CaseEventRead[]>, event) => {
      const date = new Date(event.created_at).toDateString()
      if (!grouped[date]) grouped[date] = []
      grouped[date].push(event)
      return grouped
    },
    {}
  )

  // Sort dates in ascending order (oldest first)
  return Object.entries(grouped)
    .sort(
      ([dateA], [dateB]) =>
        new Date(dateA).getTime() - new Date(dateB).getTime()
    )
    .map(([date, events]) => ({
      date: new Date(date),
      events: events.sort(
        (a, b) =>
          new Date(a.created_at).getTime() - new Date(b.created_at).getTime()
      ),
    }))
}

export function CaseFeed({
  caseId,
  workspaceId,
  caseFields,
}: {
  caseId: string
  workspaceId: string
  caseFields: CaseFieldRead[]
}) {
  const { caseEvents, caseEventsIsLoading, caseEventsError } = useCaseEvents({
    caseId,
    workspaceId,
  })
  const [overridesOnly, setOverridesOnly] = useState(false)
  const allEvents = caseEvents?.events ?? []
  const hasOverrides = allEvents.some(isOverrideEvent)
  const events = overridesOnly ? allEvents.filter(isOverrideEvent) : allEvents
  const unstartedResponseExecutions = new Set(
    allEvents.flatMap((event) =>
      event.type === "response_action_run" &&
      event.outcome === "failed" &&
      !event.run_id
        ? [event.execution_id]
        : []
    )
  )
  const users = useMemo(() => usersById(caseEvents?.users ?? []), [caseEvents])
  const caseFieldDisplayNameById = useMemo(
    () => createCaseFieldDisplayNameMap(caseFields),
    [caseFields]
  )

  if (caseEventsIsLoading) {
    return (
      <div className="mx-auto w-full">
        <div className="space-y-4">
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} className="space-y-2">
              <Skeleton className="h-6 w-full" />
              <Skeleton className="h-4 w-3/4" />
            </div>
          ))}
        </div>
      </div>
    )
  }

  if (caseEventsError) {
    return (
      <div className="mx-auto w-full">
        <div className="space-y-4">
          <div className="flex items-center justify-center p-8">
            <div className="flex items-center gap-2 text-red-600">
              <AlertCircle className="h-4 w-4" />
              <span className="text-sm">Failed to load events</span>
            </div>
          </div>
        </div>
      </div>
    )
  }

  // Rendered above the empty state too, and kept while checked, so it can be
  // unchecked when the filter leaves no events.
  const overridesToggle = (hasOverrides || overridesOnly) && (
    <div className="mb-2 flex items-center justify-end gap-2 text-xs text-muted-foreground">
      <Switch
        id="case-feed-overrides-only"
        checked={overridesOnly}
        onCheckedChange={setOverridesOnly}
      />
      <Label htmlFor="case-feed-overrides-only" className="text-xs font-normal">
        Overrides only
      </Label>
    </div>
  )

  if (events.length === 0) {
    return (
      <div className="mx-auto w-full">
        {overridesToggle}
        <div>
          <Empty>
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Clock className="size-6" />
              </EmptyMedia>
              <EmptyTitle>
                {overridesOnly ? "No overrides" : "No events yet"}
              </EmptyTitle>
              <EmptyDescription>
                {overridesOnly
                  ? "No one has overridden an agent's or a workflow's change on this case."
                  : "Events will appear here when changes are made to the case."}
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        </div>
      </div>
    )
  }

  const groupedEvents = groupEventsByDate(events)

  return (
    <div className="mx-auto w-full">
      {overridesToggle}
      <div className="space-y-4">
        {groupedEvents.map(({ date, events: dateEvents }) => (
          <div key={date.toISOString()} className="space-y-2">
            <div className="sticky top-0 z-10 -mt-2 bg-background py-2">
              <div className="flex items-center">
                <div className="text-sm font-medium">
                  {date.toLocaleDateString(undefined, {
                    weekday: "long",
                    month: "long",
                    day: "numeric",
                    year: "numeric",
                  })}
                </div>
                {/* <Separator className="ml-4 flex-1" /> */}
              </div>
            </div>

            <div className="relative">
              <div
                className="absolute inset-y-0 left-2 w-px bg-border"
                aria-hidden="true"
              />
              <div className="space-y-2">
                {dateEvents.map((event, index) => (
                  <CaseFeedEvent
                    key={index}
                    event={event}
                    users={users}
                    caseFieldDisplayNameById={caseFieldDisplayNameById}
                    unstartedResponseExecutions={unstartedResponseExecutions}
                  />
                ))}
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
