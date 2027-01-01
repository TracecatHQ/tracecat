"use client"

import type { CaseVerdict } from "@/client"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { formatBps } from "@/lib/triage"

/**
 * The triage agent's confidence in a case's verdict, shown next to the
 * verdict, or the chance the case is malicious when the verdict has no
 * confidence. Renders nothing when the case has no scored triage run, or when
 * an analyst changed the verdict, because the value belongs to the agent's.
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
    caseTriage.status === "failed" ||
    caseTriage.triage_verdict === null ||
    caseTriage.triage_verdict !== verdict
  ) {
    return null
  }
  // Unknown and suspicious verdicts have no confidence: the chance the case
  // is malicious is shown in its place.
  if (caseTriage.confidence_bps === null) {
    if (caseTriage.p_malicious_bps === null) {
      return null
    }
    return (
      <span
        className="shrink-0 text-xs tabular-nums text-muted-foreground"
        title="Chance the case is malicious, from triage"
      >
        Chance malicious {formatBps(caseTriage.p_malicious_bps)}
      </span>
    )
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
