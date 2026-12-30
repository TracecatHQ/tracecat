"use client"

import { ArrowRightIcon, CircleDashedIcon } from "lucide-react"
import type { ReactNode } from "react"
import { VERDICTS } from "@/components/cases/case-categories"
import { CASE_PANEL_GROUP_LABEL_CLASS } from "@/components/cases/case-panel-common"
import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
} from "@/components/ui/sidebar"
import { Spinner } from "@/components/ui/spinner"
import { useCaseTriage } from "@/hooks/use-case-triage"
import {
  formatBps,
  formatDuration,
  isTriageActive,
  TRIAGE_STATUS_LABELS,
} from "@/lib/triage"

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="-mx-2 flex h-7 min-w-0 items-center gap-2 px-2">
      <span className="min-w-0 truncate text-sm text-muted-foreground">
        {label}
      </span>
      <span className="ml-auto flex min-w-0 items-center gap-1.5 pr-6 text-sm tabular-nums">
        {children}
      </span>
    </div>
  )
}

/**
 * The Triage section of the case details rail: the agent run's status, the
 * engine's verdict and confidence, prior and posterior, run count and time to
 * verdict. Renders nothing for a case that was never queued for triage.
 */
export function CaseTriageSidebarGroup({
  caseId,
  workspaceId,
  compact = false,
}: {
  caseId: string
  workspaceId: string
  /** One wrapping line instead of a row per value, for when the rail is stacked above the tabs. */
  compact?: boolean
}) {
  const { caseTriage } = useCaseTriage({ workspaceId, caseId })
  if (!caseTriage) {
    return null
  }
  const active = isTriageActive(caseTriage.status)
  const verdict =
    caseTriage.engine_verdict && caseTriage.status !== "failed"
      ? VERDICTS[caseTriage.engine_verdict]
      : null
  const VerdictIcon = verdict?.icon ?? CircleDashedIcon
  // A failed run has no result: whatever verdict, confidence or timing the
  // row still carries is not shown, only the error.
  const failed = caseTriage.status === "failed"
  const seconds = failed ? null : caseTriage.time_to_verdict_seconds
  const confidenceBps = failed ? null : caseTriage.confidence_bps
  const hasOdds =
    !failed &&
    (caseTriage.prior_bps !== null || caseTriage.posterior_bps !== null)
  const statusLabel =
    active && caseTriage.run_count > 0
      ? "Triage is re-running"
      : TRIAGE_STATUS_LABELS[caseTriage.status]
  if (compact) {
    return (
      <SidebarGroup aria-label="Triage">
        <SidebarGroupLabel className={CASE_PANEL_GROUP_LABEL_CLASS}>
          Triage
        </SidebarGroupLabel>
        <SidebarGroupContent className="px-2">
          <div className="flex min-h-7 flex-wrap items-center gap-x-4 gap-y-1 text-sm tabular-nums">
            <span className="flex items-center gap-1.5" role="status">
              {active ? (
                <Spinner className="size-3.5" role="presentation" aria-hidden />
              ) : null}
              {statusLabel}
            </span>
            {failed ? null : (
              <span className="flex items-center gap-1.5">
                <VerdictIcon className="size-3.5 shrink-0 text-muted-foreground" />
                {verdict?.label ?? "No verdict"}
                {confidenceBps !== null ? (
                  <span className="text-muted-foreground">
                    {formatBps(confidenceBps)} confidence
                  </span>
                ) : null}
              </span>
            )}
            {hasOdds ? (
              <span
                className="flex items-center gap-1.5"
                title="Chance it is malicious"
              >
                {confidenceBps === null ? (
                  <span className="text-muted-foreground">
                    Chance malicious
                  </span>
                ) : null}
                <span aria-label="Prior" className="text-muted-foreground">
                  {formatBps(caseTriage.prior_bps)}
                </span>
                <ArrowRightIcon className="size-3.5 shrink-0 text-muted-foreground" />
                <span aria-label="Posterior">
                  {formatBps(caseTriage.posterior_bps)}
                </span>
              </span>
            ) : null}
            <span className="text-muted-foreground">
              {caseTriage.run_count}{" "}
              {caseTriage.run_count === 1 ? "run" : "runs"}
            </span>
            {seconds !== null && seconds !== undefined ? (
              <span className="text-muted-foreground">
                {formatDuration(seconds)} to verdict
              </span>
            ) : null}
            {caseTriage.auto_closed ? (
              <span className="text-muted-foreground">Auto-closed</span>
            ) : null}
          </div>
          {failed ? (
            <p role="alert" className="py-1 text-xs text-destructive">
              {caseTriage.error || "The triage run failed."}
            </p>
          ) : null}
        </SidebarGroupContent>
      </SidebarGroup>
    )
  }
  return (
    <SidebarGroup aria-label="Triage">
      <SidebarGroupLabel className={CASE_PANEL_GROUP_LABEL_CLASS}>
        Triage
      </SidebarGroupLabel>
      <SidebarGroupContent className="px-2">
        <div className="flex flex-col gap-1">
          <Row label="Status">
            <span className="flex items-center gap-1.5" role="status">
              {active ? (
                <Spinner className="size-3.5" role="presentation" aria-hidden />
              ) : null}
              {statusLabel}
            </span>
          </Row>
          {failed ? null : (
            <Row label="Agent verdict">
              <VerdictIcon className="size-3.5 shrink-0 text-muted-foreground" />
              <span className="truncate">{verdict?.label ?? "No verdict"}</span>
            </Row>
          )}
          {confidenceBps !== null ? (
            <Row label="Confidence">{formatBps(confidenceBps)}</Row>
          ) : null}
          {hasOdds ? (
            <Row label="Chance it is malicious">
              <span aria-label="Prior" className="text-muted-foreground">
                {formatBps(caseTriage.prior_bps)}
              </span>
              <ArrowRightIcon className="size-3.5 shrink-0 text-muted-foreground" />
              <span aria-label="Posterior">
                {formatBps(caseTriage.posterior_bps)}
              </span>
            </Row>
          ) : null}
          <Row label="Runs">{caseTriage.run_count}</Row>
          {seconds !== null && seconds !== undefined ? (
            <Row label="Time to verdict">{formatDuration(seconds)}</Row>
          ) : null}
          {caseTriage.auto_closed ? <Row label="Auto-closed">Yes</Row> : null}
          {failed ? (
            <p role="alert" className="py-1 text-xs text-destructive">
              {caseTriage.error || "The triage run failed."}
            </p>
          ) : null}
        </div>
      </SidebarGroupContent>
    </SidebarGroup>
  )
}
