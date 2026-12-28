"use client"

import {
  AlertCircle,
  ChevronDown,
  Clock,
  Link2,
  PlayIcon,
  PlusIcon,
  Unlink2,
} from "lucide-react"
import { useMemo, useState } from "react"
import type {
  CaseEventRead,
  CaseFieldRead,
  ResponsePostCheckEventRead,
  ResponsePreCheckEventRead,
  ResponseRevertEventRead,
  ResponseRunEventRead,
} from "@/client"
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
  UserMentionedEvent,
  VerdictChangedEvent,
} from "@/components/cases/cases-feed-event"
import { CreatedAtTimestamp } from "@/components/timestamps"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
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
import { useAllResponseActions } from "@/hooks/use-response-actions"
import { User } from "@/lib/auth"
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
  "user_mentioned",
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

type ResponseActivity = (
  | ResponseRunEventRead
  | ResponsePreCheckEventRead
  | ResponsePostCheckEventRead
  | ResponseRevertEventRead
) & { type: keyof typeof RESPONSE_ACTIVITY_LABELS }

function isResponseActivity(event: CaseEventRead): event is ResponseActivity {
  return (
    event.type === "response_action_run" ||
    event.type === "response_action_pre_check" ||
    event.type === "response_action_post_check" ||
    event.type === "response_action_revert"
  )
}

type ResponseActivityGroup = {
  executionId: string
  events: ResponseActivity[]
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

        {event.type === "user_mentioned" && (
          <UserMentionedEvent event={event} actor={actor} userMap={users} />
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

        {isResponseActivity(event) && (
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
              {event.type === "response_action_revert" &&
                ` (attempt ${event.attempt})`}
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

function groupEventsByDate(events: CaseEventRead[]) {
  // The API returns newest first. Reversing keeps events saved together, such
  // as a comment and its mention, in the order they were written.
  const sorted = [...events]
    .reverse()
    .sort(
      (a, b) =>
        new Date(a.created_at).getTime() - new Date(b.created_at).getTime()
    )
  const primaryRuns = new Set(
    sorted.flatMap((event) =>
      event.type === "response_action_run" ? [event.execution_id] : []
    )
  )
  const responseGroups = new Map<string, ResponseActivityGroup>()
  const rows: (
    | { event: CaseEventRead; group?: never }
    | { event: ResponseActivity; group: ResponseActivityGroup }
  )[] = sorted.map((event) => {
    if (!isResponseActivity(event)) return { event }

    const executionId =
      "source_execution_id" in event &&
      primaryRuns.has(event.source_execution_id)
        ? event.source_execution_id
        : event.execution_id
    const group = responseGroups.get(executionId) ?? { executionId, events: [] }
    group.events.push(event)
    responseGroups.set(executionId, group)
    return { event, group }
  })
  const dates = new Map<string, typeof rows>()
  for (const row of rows) {
    if (row.group && row.group.events.at(-1) !== row.event) continue
    const date = new Date(row.event.created_at).toDateString()
    const dateRows = dates.get(date) ?? []
    dateRows.push(row)
    dates.set(date, dateRows)
  }
  return Array.from(dates, ([date, rows]) => ({ date: new Date(date), rows }))
}

function ResponseActivityAccordion({
  group,
  latest,
  actionTitle,
  eventProps,
}: {
  group: ResponseActivityGroup
  latest: ResponseActivity
  actionTitle?: string
  eventProps: Omit<React.ComponentProps<typeof CaseFeedEvent>, "event">
}) {
  const root = group.events.find(
    (event) => event.execution_id === group.executionId
  )
  const actor = getFeedActor(latest.actor, eventProps.users)
  const actorName = actor instanceof User ? actor.getDisplayName() : actor.name
  const outcome = group.events.findLast(
    (event) => event.execution_id === latest.execution_id && event.outcome
  )?.outcome
  const status = outcome
    ? RESPONSE_OUTCOMES[outcome]
    : latest.started_at
      ? "running"
      : "dispatched"

  return (
    <Collapsible className="group/response">
      <CollapsibleTrigger className="relative flex w-full items-center gap-2 rounded-md text-left text-xs hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring">
        <span className="shrink-0 bg-background py-0.5 text-muted-foreground">
          <span className="block rounded-full border border-muted-foreground/70 p-px">
            <PlayIcon
              aria-hidden="true"
              className="size-3 scale-75"
              strokeWidth={3}
            />
          </span>
        </span>
        <span className="flex flex-1 flex-wrap items-center gap-x-2 gap-y-1">
          <span className="font-medium">
            {actionTitle ?? "Response action"}
          </span>
          <span>{RESPONSE_ACTIVITY_LABELS[root?.type ?? latest.type]}</span>
          <span className="text-muted-foreground">
            {root && root.type !== latest.type
              ? `${RESPONSE_ACTIVITY_LABELS[latest.type]} · `
              : ""}
            {status}
          </span>
          <span className="text-muted-foreground">{actorName}</span>
          <CreatedAtTimestamp createdAt={latest.created_at} />
        </span>
        <ChevronDown
          aria-hidden="true"
          className="mr-2 size-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]/response:rotate-180"
        />
      </CollapsibleTrigger>
      <CollapsibleContent className="ml-6 space-y-2 border-l py-2 pl-2">
        {group.events.map((event, index) => (
          <CaseFeedEvent key={index} event={event} {...eventProps} />
        ))}
      </CollapsibleContent>
    </Collapsible>
  )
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
  const { responseActions } = useAllResponseActions(
    workspaceId,
    allEvents.some(isResponseActivity)
  )
  const responseTitles = new Map(
    responseActions.map(({ id, title }) => [id, title])
  )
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
                  ? "No agent or workflow change has been overridden."
                  : "Changes to this case appear here."}
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        </div>
      </div>
    )
  }

  const groupedEvents = groupEventsByDate(events)
  const eventProps = {
    users,
    caseFieldDisplayNameById,
    unstartedResponseExecutions,
  }

  return (
    <div className="mx-auto w-full">
      {overridesToggle}
      <div className="space-y-4">
        {groupedEvents.map(({ date, rows }) => (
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
                {rows.map(({ event, group }, index) =>
                  group ? (
                    <ResponseActivityAccordion
                      key={group.executionId}
                      group={group}
                      latest={event}
                      actionTitle={responseTitles.get(event.response_action_id)}
                      eventProps={eventProps}
                    />
                  ) : (
                    <CaseFeedEvent key={index} event={event} {...eventProps} />
                  )
                )}
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
