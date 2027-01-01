"use client"

import type { ReactNode } from "react"
import { VERDICTS } from "@/components/cases/case-categories"
import { CASE_PANEL_GROUP_LABEL_CLASS } from "@/components/cases/case-panel-common"
import { TriageReviewBadge } from "@/components/cases/triage-review-badge"
import {
  TriageStatusIcon,
  TriageVerdictIcon,
} from "@/components/cases/triage-status-icon"
import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
} from "@/components/ui/sidebar"
import { useCaseTriage } from "@/hooks/use-case-triage"
import {
  formatBps,
  formatDuration,
  isTriageActive,
  isTriageRerun,
  TRIAGE_CLASS_LABELS,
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
 * agent's pick and confidence, the verdict saved from it and whether that needs
 * review, chance it is malicious, run count and time to verdict. Renders nothing for a case that was never queued for triage.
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
  // A failed run has no result of its own, only the error. An earlier run's
  // answer may remain, and is then marked as such.
  const stale = caseTriage.answer_stale ?? false
  const failed = caseTriage.status === "failed" && !stale
  const verdict =
    caseTriage.triage_verdict && !failed
      ? VERDICTS[caseTriage.triage_verdict]
      : null
  const pick =
    caseTriage.triage_class && !failed
      ? TRIAGE_CLASS_LABELS[caseTriage.triage_class]
      : null
  const needsReview = !failed && caseTriage.needs_review
  const seconds = failed ? null : caseTriage.time_to_verdict_seconds
  const confidenceBps = failed ? null : caseTriage.confidence_bps
  const hasOdds = !failed && caseTriage.p_malicious_bps !== null
  const statusLabel = isTriageRerun(caseTriage.status, caseTriage.run_count)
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
              <TriageStatusIcon
                status={active ? "running" : caseTriage.status}
              />
              {statusLabel}
            </span>
            {failed ? null : (
              <span className="flex items-center gap-1.5">
                <TriageVerdictIcon verdict={verdict?.value} />
                {verdict?.label ?? "No verdict"}
                <TriageReviewBadge
                  workspaceId={workspaceId}
                  triage={caseTriage}
                />
              </span>
            )}
            {pick || confidenceBps !== null ? (
              <span className="flex items-center gap-1.5">
                {pick ? (
                  <>
                    <span className="text-muted-foreground">Agent pick</span>
                    {pick}
                  </>
                ) : null}
                {confidenceBps !== null ? (
                  <span className="text-muted-foreground">
                    {formatBps(confidenceBps)} confidence
                  </span>
                ) : null}
              </span>
            ) : null}
            {hasOdds ? (
              <span
                className="flex items-center gap-1.5"
                title="Chance it is malicious"
              >
                <span className="text-muted-foreground">Chance malicious</span>
                {formatBps(caseTriage.p_malicious_bps)}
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
            {caseTriage.reopened ? (
              <span className="text-muted-foreground">Reopened by triage</span>
            ) : null}
            {stale ? (
              <span className="text-muted-foreground">
                Answer from an earlier run
              </span>
            ) : null}
          </div>
          {failed || stale ? (
            <p role="alert" className="py-1 text-xs text-muted-foreground">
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
              <TriageStatusIcon
                status={active ? "running" : caseTriage.status}
              />
              {statusLabel}
            </span>
          </Row>
          {failed ? null : (
            <Row label="Saved verdict">
              <TriageVerdictIcon verdict={verdict?.value} />
              <span className="truncate">{verdict?.label ?? "No verdict"}</span>
            </Row>
          )}
          {needsReview ? (
            <Row label="Review">
              <TriageReviewBadge
                workspaceId={workspaceId}
                triage={caseTriage}
              />
            </Row>
          ) : null}
          {pick ? <Row label="Agent pick">{pick}</Row> : null}
          {confidenceBps !== null ? (
            <Row label="Confidence">{formatBps(confidenceBps)}</Row>
          ) : null}
          {hasOdds ? (
            <Row label="Chance it is malicious">
              {formatBps(caseTriage.p_malicious_bps)}
            </Row>
          ) : null}
          <Row label="Runs">{caseTriage.run_count}</Row>
          {seconds !== null && seconds !== undefined ? (
            <Row label="Time to verdict">{formatDuration(seconds)}</Row>
          ) : null}
          {caseTriage.auto_closed ? <Row label="Auto-closed">Yes</Row> : null}
          {caseTriage.reopened ? (
            <Row label="Reopened by triage">Yes</Row>
          ) : null}
          {stale ? <Row label="Answer from">An earlier run</Row> : null}
          {failed || stale ? (
            <p role="alert" className="py-1 text-xs text-muted-foreground">
              {caseTriage.error || "The triage run failed."}
            </p>
          ) : null}
        </div>
      </SidebarGroupContent>
    </SidebarGroup>
  )
}
