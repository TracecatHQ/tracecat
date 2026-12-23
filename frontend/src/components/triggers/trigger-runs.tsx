"use client"

import {
  CircleDotIcon,
  MousePointerClickIcon,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  TriggerRead,
  TriggerRunRead,
  TriggerStoppedEventRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { getExecutionStatusIcon } from "@/components/executions/nav"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import { getTriggerOriginHref } from "@/components/triggers/trigger-kind-icons"
import { Button } from "@/components/ui/button"
import {
  type TriggerPagedList,
  type TriggerRunFilters,
  type TriggerRunStatus,
  type TriggerRunTarget,
  useTriggerRunOrigin,
  useTriggerRuns,
} from "@/hooks/use-trigger-runs"
import { getErrorStatus } from "@/lib/errors"
import { executionId as parseExecutionId } from "@/lib/event-history"
import { SESSIONS_SESSION_PARAM } from "@/lib/sessions"
import { formatRelative } from "@/lib/time"
import { cn } from "@/lib/utils"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

/** Where a run opens: the workflow run page or the agent's session. */
export function triggerRunHref(
  workspaceId: string,
  run: TriggerRunRead
): string | null {
  if (run.target_type === "agent") {
    if (!run.session_id) {
      return null
    }
    return `/workspaces/${workspaceId}/sessions?${SESSIONS_SESSION_PARAM}=${encodeURIComponent(run.session_id)}`
  }
  const { wf, exec } = parseExecutionId(run.wf_exec_id)
  return `/workspaces/${workspaceId}/workflows/${wf}/executions/${exec}`
}

function runFallbackName(run: TriggerRunRead): string {
  return run.target_type === "agent"
    ? "Deleted agent session"
    : "Deleted workflow"
}

/** Display labels for run statuses, in filter order. */
export const RUN_STATUS_OPTIONS: { value: TriggerRunStatus; label: string }[] =
  [
    { value: "RUNNING", label: "Running" },
    { value: "COMPLETED", label: "Completed" },
    { value: "FAILED", label: "Failed" },
    { value: "CANCELED", label: "Canceled" },
    { value: "TERMINATED", label: "Terminated" },
    { value: "TIMED_OUT", label: "Timed out" },
    { value: "CONTINUED_AS_NEW", label: "Continued as new" },
  ]

const RUN_STATUS_FILTER_OPTIONS: FilterOption<TriggerRunStatus>[] =
  RUN_STATUS_OPTIONS.map(({ value, label }) => ({
    value,
    label,
    renderIcon: () => getExecutionStatusIcon(value, "size-3.5 shrink-0"),
  }))

/** All of a trigger's agent targets, as one Target filter entry. */
const AGENTS_TARGET = "agents"

/**
 * The Target filter's entries: each workflow target by name, and every agent
 * as one "Agents" entry (a run doesn't record which agent target it was).
 */
function runTargetOptions(trigger: TriggerRead): FilterOption[] {
  const options: FilterOption[] = trigger.bindings
    .filter((binding) => binding.target_type === "workflow")
    .map((binding) => ({
      value: workflowUuidToShortId(binding.target_id),
      label: binding.target_name,
      icon: WorkflowIcon,
      iconClassName: "text-muted-foreground",
    }))
  if (trigger.bindings.some((binding) => binding.target_type === "agent")) {
    options.push({
      value: AGENTS_TARGET,
      label: "Agents",
      icon: MousePointerClickIcon,
      iconClassName: "text-muted-foreground",
    })
  }
  return options
}

/**
 * The runs a trigger started, with Status and Target filters. The Target
 * filter shows only when the trigger has more than one target.
 */
export function TriggerRunsPanel({
  workspaceId,
  trigger,
}: {
  workspaceId: string
  trigger: TriggerRead
}) {
  const [statusFilter, setStatusFilter] = useState<
    MultiFilterState<TriggerRunStatus>
  >(createEmptyMultiFilter)
  const [targetFilter, setTargetFilter] = useState<MultiFilterState<string>>(
    createEmptyMultiFilter
  )
  const serverStatuses =
    statusFilter.mode === "include" ? statusFilter.values : []
  const singleTarget =
    targetFilter.mode === "include" && targetFilter.values.length === 1
      ? targetFilter.values[0]
      : undefined
  let filters: TriggerRunFilters = { statuses: serverStatuses }
  if (singleTarget === AGENTS_TARGET) {
    filters = { ...filters, targetType: "agent" }
  } else if (singleTarget) {
    filters = { ...filters, workflowId: singleTarget }
  }
  const runs = useTriggerRuns(workspaceId, trigger.id, { filters })
  const targetOptions = runTargetOptions(trigger)
  const hasMultipleTargets = trigger.bindings.length > 1
  const hasFilterChips =
    isMultiFilterActive(statusFilter) ||
    (hasMultipleTargets && isMultiFilterActive(targetFilter))
  const filteredRuns = {
    ...runs,
    items: runs.items.filter((run) => {
      const runTarget =
        run.target_type === "agent" ? AGENTS_TARGET : (run.workflow_id ?? "")
      return (
        matchesMultiFilter(run.status, statusFilter) &&
        (!hasMultipleTargets || matchesMultiFilter(runTarget, targetFilter))
      )
    }),
  }

  const runFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <CircleDotIcon className="size-3.5 text-muted-foreground" />,
      options: RUN_STATUS_FILTER_OPTIONS,
      value: statusFilter.values,
      onChange: (values) =>
        setStatusFilter((prev) => ({
          ...prev,
          values: values.filter((v): v is TriggerRunStatus =>
            RUN_STATUS_FILTER_OPTIONS.some((option) => option.value === v)
          ),
        })),
    },
    ...(hasMultipleTargets
      ? [
          {
            kind: "multi" as const,
            key: "target",
            label: "Target",
            icon: <WorkflowIcon className="size-3.5 text-muted-foreground" />,
            options: targetOptions,
            value: targetFilter.values,
            onChange: (values: string[]) =>
              setTargetFilter((prev) => ({ ...prev, values })),
          },
        ]
      : []),
  ]

  return (
    <section className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <p className="text-xs text-muted-foreground">
          Workflow runs and agent sessions this trigger started, running ones
          first.
        </p>
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          {isMultiFilterActive(statusFilter) ? (
            <CaseMultiFilterChip
              label="Status"
              noun="status"
              icon={
                <CircleDotIcon className="size-3.5 text-muted-foreground" />
              }
              options={RUN_STATUS_FILTER_OPTIONS}
              value={statusFilter.values}
              onChange={(values) =>
                setStatusFilter((prev) => ({
                  ...prev,
                  values: values.filter((v): v is TriggerRunStatus =>
                    RUN_STATUS_FILTER_OPTIONS.some(
                      (option) => option.value === v
                    )
                  ),
                }))
              }
              mode={statusFilter.mode}
              onModeChange={(mode) =>
                setStatusFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          {hasMultipleTargets && isMultiFilterActive(targetFilter) ? (
            <CaseMultiFilterChip
              label="Target"
              noun="target"
              icon={<WorkflowIcon className="size-3.5 text-muted-foreground" />}
              options={targetOptions}
              value={targetFilter.values}
              onChange={(values) =>
                setTargetFilter((prev) => ({ ...prev, values }))
              }
              mode={targetFilter.mode}
              onModeChange={(mode) =>
                setTargetFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          <CaseAddFilterMenu
            properties={runFilterProperties}
            showLabel={!hasFilterChips}
          />
        </div>
      </div>
      <PagedList
        list={filteredRuns}
        empty={
          hasFilterChips
            ? "No runs match these filters."
            : "No runs yet. Runs appear here once the trigger starts one."
        }
        forbidden="You need permission to view workflow runs or agents to see this trigger's runs."
        renderItem={(run) => (
          <RunRow key={run.wf_exec_id} workspaceId={workspaceId} run={run} />
        )}
      />
    </section>
  )
}

function RunRow({
  workspaceId,
  run,
}: {
  workspaceId: string
  run: TriggerRunRead
}) {
  const isAgent = run.target_type === "agent"
  const Icon = isAgent ? MousePointerClickIcon : WorkflowIcon
  const href = triggerRunHref(workspaceId, run)
  const name = run.target_name ?? runFallbackName(run)
  return (
    <div className="flex items-center gap-3 px-4 py-2.5">
      <span title={run.status.toLowerCase()}>
        {getExecutionStatusIcon(run.status, "size-4 shrink-0")}
      </span>
      <Icon className="size-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        {href ? (
          <Link
            href={href}
            className="block truncate text-xs font-medium hover:underline"
          >
            {name}
          </Link>
        ) : (
          <span className="block truncate text-xs font-medium">{name}</span>
        )}
      </div>
      {/* The icon says the same; narrow screens give the name the room. */}
      <span className="hidden w-14 shrink-0 text-xs text-muted-foreground sm:inline">
        {isAgent ? "Agent" : "Workflow"}
      </span>
      <span
        className="w-28 shrink-0 text-right text-xs text-muted-foreground"
        title={new Date(run.start_time).toLocaleString()}
      >
        {formatRelative(run.start_time)}
      </span>
    </div>
  )
}

/**
 * A trigger's events that stopped retrying (object storage events, or
 * requests to a webhook with wait mode off). The page reads the list on load
 * for its tab's count and passes it in.
 */
export function TriggerStoppedEventsPanel({
  events,
  kind = "object_storage",
}: {
  events: TriggerPagedList<TriggerStoppedEventRead>
  /** Which kind's events these are; the description differs. */
  kind?: "object_storage" | "webhook"
}) {
  return (
    <section className="space-y-3">
      <div>
        <p className="text-xs text-muted-foreground">
          {kind === "webhook"
            ? "Requests to this webhook whose targets failed to start 8 times in a row. They are no longer retried."
            : "Events from this trigger's source and key prefix whose targets failed to start 8 times in a row. They are no longer retried. An error can name another trigger's targets on the same source."}
        </p>
      </div>
      <PagedList
        list={events}
        empty="No stopped events."
        forbidden="You need permission to view workflow runs and agents to see this trigger's stopped events."
        renderItem={(event, index) => (
          <div
            // Events have no ID of their own here; the list only grows.
            key={index}
            className="space-y-1 px-4 py-2.5"
          >
            <div className="flex items-center justify-between gap-3 text-xs">
              <span className="font-medium">
                Event received {formatRelative(event.created_at)}
              </span>
              <span
                className="text-muted-foreground"
                title={new Date(event.created_at).toLocaleString()}
              >
                {event.attempts} attempts
              </span>
            </div>
            {event.error ? (
              <p className="break-words font-mono text-xs text-muted-foreground">
                {event.error}
              </p>
            ) : null}
          </div>
        )}
      />
    </section>
  )
}

function PagedList<T>({
  list,
  empty,
  forbidden,
  renderItem,
}: {
  list: TriggerPagedList<T>
  empty: string
  forbidden: string
  renderItem: (item: T, index: number) => React.ReactNode
}) {
  if (list.isLoading) {
    return <p className="text-xs text-muted-foreground">Loading...</p>
  }
  if (list.error) {
    return (
      <p className="text-xs text-destructive">
        {getErrorStatus(list.error) === 403
          ? forbidden
          : `Couldn't load this list. ${describeTriggerError(list.error)}`}
      </p>
    )
  }
  if (list.items.length === 0 && !list.hasNextPage) {
    return (
      <p className="rounded-md border border-dashed px-4 py-6 text-center text-xs text-muted-foreground">
        {empty}
      </p>
    )
  }
  return (
    <div className="space-y-2">
      {/* A page can come back empty (child runs are filtered out) with more after it. */}
      {list.items.length > 0 ? (
        <div className="divide-y rounded-md border">
          {list.items.map(renderItem)}
        </div>
      ) : null}
      {list.hasNextPage ? (
        <Button
          variant="outline"
          size="sm"
          className="h-7"
          disabled={list.isFetchingNextPage}
          onClick={list.fetchNextPage}
        >
          Load more
        </Button>
      ) : null}
    </div>
  )
}

/**
 * "Started by <trigger>" for a workflow run or an agent session, linking to
 * the trigger. Renders nothing when no trigger started it or it can't be read.
 */
export function StartedByTrigger({
  workspaceId,
  target,
  className,
}: {
  workspaceId: string
  target: TriggerRunTarget
  className?: string
}) {
  const canReadTriggers = useScopeCheck("trigger:read")
  const { data: origin } = useTriggerRunOrigin(workspaceId, target, {
    enabled: canReadTriggers === true,
  })
  if (canReadTriggers !== true || !origin) {
    return null
  }
  let label: string
  if (origin.name) {
    label = origin.name
  } else if (origin.deleted === true) {
    label = "a deleted trigger"
  } else {
    label = "a trigger"
  }
  const href = origin.name
    ? getTriggerOriginHref(workspaceId, origin.trigger_id, origin.kind)
    : null
  return (
    <span
      className={cn(
        "inline-flex min-w-0 items-center gap-1 text-xs text-muted-foreground",
        className
      )}
    >
      <ZapIcon className="size-3 shrink-0" />
      <span className="shrink-0">Started by</span>
      {href ? (
        <Link
          href={href}
          className="truncate font-medium text-foreground hover:underline"
        >
          {label}
        </Link>
      ) : (
        <span
          className={cn(
            "truncate",
            origin.name && "font-medium text-foreground"
          )}
        >
          {label}
        </span>
      )}
    </span>
  )
}
