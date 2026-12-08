"use client"

import type { ReactNode } from "react"
import type { EventFailure, WorkflowRunReadMinimal } from "@/client"
import { CollectionObjectResult } from "@/components/executions/collection-object-result"
import { ExternalObjectResult } from "@/components/executions/external-object-result"
import { JsonViewWithControls } from "@/components/json-viewer"
import { Skeleton } from "@/components/ui/skeleton"
import {
  WF_COMPLETED_EVENT_REF,
  WF_FAILURE_EVENT_REF,
  WF_TRIGGER_EVENT_REF,
} from "@/lib/event-history"
import { useCompactWorkflowExecution } from "@/lib/hooks"
import {
  isCollectionStoredObject,
  isExternalStoredObject,
} from "@/lib/stored-object"

const SYNTHETIC_EVENT_PREFIX = "__workflow_"

/** The inputs, result and error of a run, as {@link CaseTaskRunResults} shows them. */
export interface CaseTaskRunOutcome {
  inputs: unknown
  result: unknown
  /** ID of the event that holds the result, which a stored result is read by. */
  resultEventId: number | null
  error: EventFailure | null
}

type RunEvent = NonNullable<
  ReturnType<typeof useCompactWorkflowExecution>["execution"]
>["events"][number]

/**
 * Read what a run started with, returned and failed with from its events.
 *
 * These are what a revert or a check reads as `TRIGGER` and `RUN.result`: the inputs
 * the run was started with and what the run returned.
 */
export function getCaseTaskRunOutcome(
  events: readonly RunEvent[]
): CaseTaskRunOutcome {
  function byRef(ref: string) {
    return events.find((event) => event.action_ref === ref)
  }
  const steps = events.filter(
    (event) => !event.action_ref.startsWith(SYNTHETIC_EVENT_PREFIX)
  )
  const failedStep = steps.find((event) => event.action_error != null)
  const completed = byRef(WF_COMPLETED_EVENT_REF)
  return {
    inputs: byRef(WF_TRIGGER_EVENT_REF)?.action_input,
    result: completed?.action_result,
    resultEventId: completed?.source_event_id ?? null,
    error:
      byRef(WF_FAILURE_EVENT_REF)?.action_error ??
      failedStep?.action_error ??
      null,
  }
}

function ResultsField({
  label,
  children,
}: {
  label: string
  children: ReactNode
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <span className="text-[11px] text-muted-foreground">{label}</span>
      {children}
    </div>
  )
}

function isEmpty(value: unknown): boolean {
  return value === undefined || value === null
}

/** The inputs, result and error of a workflow or action run, loaded when shown. */
export function CaseTaskRunResults({ run }: { run: WorkflowRunReadMinimal }) {
  const { execution, executionIsLoading, executionError } =
    useCompactWorkflowExecution(run.id, { runId: run.run_id })

  if (executionIsLoading) {
    return (
      <div className="flex flex-col gap-2">
        <Skeleton className="h-4 w-24" />
        <Skeleton className="h-16 w-full" />
      </div>
    )
  }
  if (executionError || !execution) {
    return (
      <p className="text-xs text-red-600 dark:text-red-400">
        Failed to load results
        {executionError ? `: ${executionError.message}` : null}
      </p>
    )
  }
  const { inputs, result, resultEventId, error } = getCaseTaskRunOutcome(
    execution.events
  )
  const running = execution.status === "RUNNING"
  return (
    <div className="flex flex-col gap-4">
      <ResultsField label="Inputs">
        {isEmpty(inputs) ? (
          <p className="text-xs text-muted-foreground">No inputs</p>
        ) : (
          <JsonViewWithControls
            src={inputs}
            defaultExpanded
            copyPrefix="TRIGGER"
            copyMode="jsonpath-and-payload"
          />
        )}
      </ResultsField>
      {error ? (
        <ResultsField label="Error">
          <pre className="whitespace-pre-wrap break-words rounded-md border border-red-600/20 p-2 font-mono text-[11px] text-red-600 dark:border-red-400/20 dark:text-red-400">
            {error.root_cause_message ?? error.message}
          </pre>
        </ResultsField>
      ) : null}
      {error && isEmpty(result) ? null : (
        <ResultsField label="Result">
          {isEmpty(result) ? (
            <p className="text-xs text-muted-foreground">
              {running ? "Still running" : "No result"}
            </p>
          ) : isExternalStoredObject(result) && resultEventId !== null ? (
            <ExternalObjectResult
              executionId={run.id}
              runId={run.run_id}
              eventId={resultEventId}
              external={result}
            />
          ) : isCollectionStoredObject(result) && resultEventId !== null ? (
            <CollectionObjectResult
              executionId={run.id}
              runId={run.run_id}
              eventId={resultEventId}
              collection={result}
              copyMode="jsonpath-and-payload"
              copyPrefix="RUN.result"
            />
          ) : (
            <JsonViewWithControls
              src={result}
              defaultExpanded
              copyPrefix="RUN.result"
              copyMode="jsonpath-and-payload"
            />
          )}
        </ResultsField>
      )}
    </div>
  )
}
