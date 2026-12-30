"use client"

import type { CaseVerdict } from "@/client"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { formatBps } from "@/lib/triage"

/**
 * The triage engine's confidence in a case's verdict, shown next to the
 * verdict. Renders nothing when the case has no scored triage run, or when an
 * analyst changed the verdict, because the confidence belongs to the agent's.
 */
export function CaseTriageConfidence({
  caseId,
  workspaceId,
  verdict,
}: {
  caseId: string
  workspaceId: string
  /** The case's current verdict. */
  verdict: CaseVerdict | null | undefined
}) {
  const { caseTriage } = useCaseTriage({ workspaceId, caseId })
  if (
    !caseTriage ||
    caseTriage.confidence_bps === null ||
    caseTriage.engine_verdict === null ||
    caseTriage.engine_verdict !== verdict
  ) {
    return null
  }
  return (
    <span
      className="shrink-0 text-xs tabular-nums text-muted-foreground"
      title="Triage confidence in the agent's verdict"
    >
      {formatBps(caseTriage.confidence_bps)} confidence
    </span>
  )
}
