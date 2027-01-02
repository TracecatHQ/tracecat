"use client"

import type { CaseVerdict } from "@/client"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { formatBps, TRIAGE_CLASS_LABELS } from "@/lib/triage"

/**
 * The triage agent's own pick and its confidence, shown next to the case
 * verdict it was saved as, or the chance the case is malicious when the run has
 * no confidence. The pick is named because the saved verdict can differ: a
 * malicious pick below the cut-off is saved as suspicious. Renders nothing when
 * the case has no scored triage run, or when an analyst changed the verdict.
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
      title="The agent's own pick and its confidence in it"
    >
      {caseTriage.triage_class
        ? `Agent: ${TRIAGE_CLASS_LABELS[caseTriage.triage_class].toLowerCase()} ${formatBps(caseTriage.confidence_bps)}`
        : `${formatBps(caseTriage.confidence_bps)} confidence`}
    </span>
  )
}
