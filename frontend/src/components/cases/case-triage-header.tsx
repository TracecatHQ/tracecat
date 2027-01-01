"use client"

import type { ReactNode } from "react"
import type { CaseTriageRead, CaseVerdict } from "@/client"
import { VERDICTS } from "@/components/cases/case-categories"
import { VerdictSelect } from "@/components/cases/case-panel-selectors"
import {
  TriageStatusIcon,
  TriageVerdictIcon,
} from "@/components/cases/triage-status-icon"
import {
  formatBps,
  formatDuration,
  isTriageActive,
  isTriageRerun,
} from "@/lib/triage"

/** Props for {@link CaseTriageHeader}. */
export interface CaseTriageHeaderProps {
  caseTriage: CaseTriageRead
  /** The case's current verdict, which an analyst may have changed. */
  verdict: CaseVerdict | null | undefined
  onVerdictChange: (verdict: CaseVerdict | null) => Promise<unknown>
  /** Controls shown after the verdict select. */
  actions?: ReactNode
}

/**
 * The outcome of a case's triage run, above its hypotheses: the agent's
 * verdict, the chance the case is malicious, the summary, and how the run is
 * going. The verdict select changes the case verdict over the agent's.
 */
export function CaseTriageHeader({
  caseTriage,
  verdict,
  onVerdictChange,
  actions,
}: CaseTriageHeaderProps) {
  // A failed run has no result, whatever the row still carries.
  const failed = caseTriage.status === "failed"
  const active = isTriageActive(caseTriage.status)
  const agentVerdict = failed ? null : caseTriage.triage_verdict
  const overridden =
    agentVerdict !== null && Boolean(verdict) && verdict !== agentVerdict
  let title = agentVerdict ? VERDICTS[agentVerdict].label : "No verdict"
  if (active && !agentVerdict) {
    title = "No verdict yet"
  }

  return (
    <section
      aria-label="Triage result"
      className="flex flex-col gap-3 border-b pb-5"
    >
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div className="flex items-center gap-2">
          <TriageVerdictIcon verdict={agentVerdict} className="size-4" />
          <h3 className="text-sm font-medium">{title}</h3>
        </div>
        {!failed && caseTriage.p_malicious_bps !== null ? (
          <span className="text-xs tabular-nums text-muted-foreground">
            {formatBps(caseTriage.p_malicious_bps)} chance malicious
          </span>
        ) : null}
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
      {failed ? (
        <p role="alert" className="text-xs leading-5 text-muted-foreground">
          {caseTriage.error || "The triage run failed."}
        </p>
      ) : null}
      {!failed && caseTriage.summary ? (
        <p className="max-w-prose text-sm leading-6">{caseTriage.summary}</p>
      ) : null}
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
      label = "Triage failed"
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
