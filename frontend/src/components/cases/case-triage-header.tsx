"use client"

import { CircleAlertIcon } from "lucide-react"
import type { ReactNode } from "react"
import type {
  CaseTriageRead,
  CaseVerdict,
  CaseWriteRead,
  RecommendedActionRead,
  ToolCallRead,
  TriageEntityRead,
  VerdictMappingRead,
} from "@/client"
import {
  PRIORITIES,
  SEVERITIES,
  VERDICTS,
} from "@/components/cases/case-categories"
import { VerdictSelect } from "@/components/cases/case-panel-selectors"
import { TriageReviewBadge } from "@/components/cases/triage-review-badge"
import {
  TriageStatusIcon,
  TriageVerdictIcon,
} from "@/components/cases/triage-status-icon"
import { TriageText } from "@/components/cases/triage-text"
import {
  ENTITY_ROLE_LABELS,
  ENTITY_TYPE_LABELS,
  formatBps,
  formatDuration,
  formatInjectionSignal,
  isKeyOf,
  isTriageActive,
  isTriageRerun,
  TRIAGE_CLASS_LABELS,
} from "@/lib/triage"

const CASE_WRITE_LABELS: Record<CaseWriteRead["field"], string> = {
  description: "Description",
  severity: "Severity",
  priority: "Priority",
}

/** Props for {@link CaseTriageHeader}. */
export interface CaseTriageHeaderProps {
  workspaceId: string
  caseTriage: CaseTriageRead
  /** The case's current verdict, which an analyst may have changed. */
  verdict: CaseVerdict | null | undefined
  onVerdictChange: (verdict: CaseVerdict | null) => Promise<unknown>
  /** Controls shown after the verdict select. */
  actions?: ReactNode
}

/**
 * The outcome of a case's triage run, above its hypotheses: the saved verdict
 * and whether it needs review, the agent's own pick, how the run is going, what
 * limits the verdict, the summary, the recommended actions and the entities
 * involved. The verdict select changes the case verdict over the saved one.
 */
export function CaseTriageHeader({
  workspaceId,
  caseTriage,
  verdict,
  onVerdictChange,
  actions,
}: CaseTriageHeaderProps) {
  // A failed run has no result of its own; an earlier run's answer may remain.
  const failed = caseTriage.status === "failed" && !caseTriage.answer_stale
  const active = isTriageActive(caseTriage.status)
  const savedVerdict = failed ? null : caseTriage.triage_verdict
  const overridden =
    savedVerdict !== null && Boolean(verdict) && verdict !== savedVerdict
  let title = savedVerdict ? VERDICTS[savedVerdict].label : "No verdict"
  if (active && !savedVerdict) {
    title = "No verdict yet"
  }

  return (
    <section
      aria-label="Triage result"
      className="flex flex-col gap-3 border-b pb-5"
    >
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div className="flex items-center gap-2">
          <TriageVerdictIcon verdict={savedVerdict} className="size-4" />
          <h3 className="text-sm font-medium">{title}</h3>
          {failed ? null : (
            <TriageReviewBadge workspaceId={workspaceId} triage={caseTriage} />
          )}
        </div>
        {failed ? null : <AgentPick caseTriage={caseTriage} />}
        <RunStatus caseTriage={caseTriage} />
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {overridden ? (
            <span className="text-xs text-muted-foreground">
              Changed by an analyst
            </span>
          ) : null}
          <VerdictSelect
            verdict={verdict ?? null}
            onValueChange={onVerdictChange}
            triggerClassName="h-7 w-auto rounded-md border px-2"
          />
          {actions}
        </div>
      </div>
      {caseTriage.status === "failed" ? (
        <p role="alert" className="text-xs leading-5 text-muted-foreground">
          {caseTriage.answer_stale ? (
            <span className="font-medium text-foreground">
              The latest run failed, so this is the answer of an earlier run.{" "}
            </span>
          ) : null}
          {caseTriage.error || "The triage run failed."}
        </p>
      ) : null}
      {failed ? null : <TriageAnswer caseTriage={caseTriage} />}
    </section>
  )
}

/** The agent's own malicious or benign pick, before the cut-offs are applied. */
function AgentPick({ caseTriage }: { caseTriage: CaseTriageRead }) {
  const { triage_class, confidence_bps, p_malicious_bps } = caseTriage
  if (!triage_class) {
    return p_malicious_bps === null ? null : (
      <span className="text-xs tabular-nums text-muted-foreground">
        {formatBps(p_malicious_bps)} chance malicious
      </span>
    )
  }
  return (
    <span className="text-xs tabular-nums text-muted-foreground">
      Agent pick:{" "}
      <span className="font-medium text-foreground">
        {TRIAGE_CLASS_LABELS[triage_class]}
      </span>
      {confidence_bps === null
        ? null
        : `, ${formatBps(confidence_bps)} confident`}
    </span>
  )
}

/** The settings this run's pick was turned into a verdict with. */
function VerdictMapping({ mapping }: { mapping: VerdictMappingRead }) {
  const needsReview = mapping.needs_review_verdicts
    .map((verdict) => VERDICTS[verdict].label)
    .join(", ")
  return (
    <p className="text-xs leading-5 text-muted-foreground">
      Cut-offs for this run: malicious{" "}
      {formatBps(mapping.malicious_min_confidence_bps, 2)}, benign{" "}
      {formatBps(mapping.benign_min_confidence_bps, 2)}. Verdicts that need
      review: {needsReview}.
    </p>
  )
}

/** The answer's limits, summary, recommended actions and entities. */
function TriageAnswer({ caseTriage }: { caseTriage: CaseTriageRead }) {
  const notices = answerNotices(caseTriage)
  const actions = caseTriage.recommended_actions ?? []
  const entities = caseTriage.entities ?? []
  const writes = caseTriage.case_writes ?? []
  return (
    <>
      {caseTriage.verdict_mapping ? (
        <VerdictMapping mapping={caseTriage.verdict_mapping} />
      ) : null}
      {notices.length > 0 ? (
        <ul aria-label="Verdict notices" className="flex flex-col gap-1">
          {notices.map((notice) => (
            <li
              key={notice}
              className="flex max-w-prose items-start gap-1.5 text-xs leading-5"
            >
              <CircleAlertIcon className="mt-[3px] size-3.5 shrink-0 text-muted-foreground" />
              {notice}
            </li>
          ))}
        </ul>
      ) : null}
      {caseTriage.summary ? (
        <p className="max-w-prose text-sm leading-6">
          <TriageText text={caseTriage.summary} />
        </p>
      ) : null}
      {actions.length > 0 ? <RecommendedActions actions={actions} /> : null}
      {entities.length > 0 ? (
        <Entities entities={entities} calls={caseTriage.tool_calls ?? []} />
      ) : null}
      {writes.length > 0 ? <CaseWrites writes={writes} /> : null}
    </>
  )
}

/** What an analyst should know before trusting the verdict. */
function answerNotices(caseTriage: CaseTriageRead): string[] {
  const notices: string[] = []
  if (caseTriage.reopened) {
    notices.push(
      "Triage had closed this case as benign. A later run found it malicious and opened it again."
    )
  }
  if (caseTriage.closed_outside_auto_close) {
    notices.push(
      "The case was closed during this run, but not by an auto-close rule or directly by a person. A tool or workflow the agent ran may have closed it."
    )
  }
  if (caseTriage.triage_verdict && caseTriage.verdict_supported === false) {
    notices.push(
      caseTriage.triage_verdict === "unknown"
        ? "No cited tool call backs the agent's pick, so the verdict was saved as unknown."
        : "No cited tool call backs this verdict, so triage does not close the case on it."
    )
  }
  const signals = caseTriage.injection_signals ?? []
  if (signals.length > 0) {
    notices.push(
      `The case data may contain a prompt injection (${signals.map(formatInjectionSignal).join(", ")}), so triage does not close the case.`
    )
  }
  return notices
}

function RecommendedActions({ actions }: { actions: RecommendedActionRead[] }) {
  return (
    <section
      aria-label="Recommended actions"
      className="flex flex-col gap-1.5 text-xs"
    >
      <h4 className="text-muted-foreground">Recommended actions</h4>
      <ol className="flex max-w-prose list-decimal flex-col gap-1.5 pl-4 marker:text-muted-foreground">
        {actions.map((action) => (
          <li key={action.title} className="break-words pl-1 leading-5">
            <span className="font-medium">
              <TriageText text={action.title} />
            </span>
            {action.rationale ? (
              <p className="text-muted-foreground">
                <TriageText text={action.rationale} />
              </p>
            ) : null}
          </li>
        ))}
      </ol>
    </section>
  )
}

/** Where an entity's value was read from, in words. */
function entityOrigin(
  entity: TriageEntityRead,
  calls: readonly ToolCallRead[]
): string {
  if (entity.source === "payload") {
    return `From the case payload, ${entity.path}`
  }
  const call = calls.find(({ id }) => id === entity.tool_call_id)
  const name = call ? `${call.display_name} (${call.ref})` : "a tool call"
  return `From the ${entity.part ?? "result"} of ${name}, ${entity.path}`
}

function Entities({
  entities,
  calls,
}: {
  entities: TriageEntityRead[]
  calls: readonly ToolCallRead[]
}) {
  return (
    <section aria-label="Entities" className="flex flex-col gap-1.5 text-xs">
      <h4 className="text-muted-foreground">Entities</h4>
      <ul className="flex flex-wrap gap-1.5">
        {entities.map((entity) => (
          <li
            key={`${entity.type}:${entity.value}:${entity.path}`}
            title={`${entity.value}\n${entityOrigin(entity, calls)}`}
            className="flex h-6 min-w-0 max-w-full items-center gap-1.5 rounded-md border px-2 text-[11px]"
          >
            <span className="shrink-0 text-muted-foreground">
              {ENTITY_TYPE_LABELS[entity.type]}
            </span>
            <code className="min-w-0 max-w-[280px] truncate font-mono">
              {entity.value}
            </code>
            {entity.role ? (
              <span className="shrink-0 border-l pl-1.5 text-muted-foreground">
                {ENTITY_ROLE_LABELS[entity.role]}
              </span>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  )
}

function RunStatus({ caseTriage }: { caseTriage: CaseTriageRead }) {
  const rerun = isTriageRerun(caseTriage.status, caseTriage.run_count)
  const seconds = caseTriage.time_to_verdict_seconds
  let label: string
  switch (caseTriage.status) {
    case "pending":
      label = rerun ? "Triage is queued to run again" : "Triage is queued"
      break
    case "running":
      label = rerun ? "Triage is running again" : "Triage is running"
      break
    case "failed":
      label = caseTriage.answer_stale ? "Latest run failed" : "Triage failed"
      break
    case "completed":
      label =
        seconds !== null && seconds !== undefined
          ? `Completed in ${formatDuration(seconds)}`
          : "Completed"
      break
  }
  return (
    <span
      role="status"
      className="flex items-center gap-1.5 text-xs tabular-nums text-muted-foreground"
    >
      <TriageStatusIcon status={caseTriage.status} />
      {label}
      {caseTriage.auto_closed ? ", case closed automatically" : ""}
    </span>
  )
}

function caseWriteValue({ field, value }: CaseWriteRead): string {
  if (field === "severity" && isKeyOf(SEVERITIES, value)) {
    return SEVERITIES[value].label
  }
  if (field === "priority" && isKeyOf(PRIORITIES, value)) {
    return PRIORITIES[value].label
  }
  return value
}

/** What triage did with a field: set it, or why it left the field alone. */
function caseWriteReason(write: CaseWriteRead): string {
  if (write.skipped_person_edit || write.skipped_reason === "person_edit") {
    return "Kept as is, because a person had edited it"
  }
  return write.skipped_reason === "already_set"
    ? "Kept as is, because it already had a value"
    : "Set by triage"
}

/** The case fields triage filled in, and those it left as they were. */
function CaseWrites({ writes }: { writes: CaseWriteRead[] }) {
  return (
    <section
      aria-label="Case fields set by triage"
      className="flex flex-col gap-1.5 text-xs"
    >
      <h4 className="text-muted-foreground">Case fields</h4>
      <ul className="flex max-w-prose flex-col gap-1">
        {writes.map((write) => {
          const value = caseWriteValue(write)
          const skipped =
            write.skipped_person_edit || Boolean(write.skipped_reason)
          return (
            <li
              key={write.field}
              className="grid grid-cols-[96px_minmax(0,1fr)] gap-x-2 leading-5"
            >
              <span className="text-muted-foreground">
                {CASE_WRITE_LABELS[write.field]}
              </span>
              <div className="min-w-0">
                <span>{caseWriteReason(write)}</span>
                {write.field === "description" ? null : (
                  <span>
                    {skipped ? ". Triage suggested " : ": "}
                    <span className="font-medium">{value}</span>
                  </span>
                )}
                {write.field === "description" && skipped ? (
                  <details className="text-muted-foreground">
                    <summary className="w-fit cursor-pointer hover:text-foreground">
                      Suggested description
                    </summary>
                    <p className="whitespace-pre-wrap break-words pt-1">
                      {value}
                    </p>
                  </details>
                ) : null}
              </div>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
