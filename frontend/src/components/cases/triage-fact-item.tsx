"use client"

import {
  CircleIcon,
  CircleMinusIcon,
  CirclePlusIcon,
  type LucideIcon,
  SplitIcon,
} from "lucide-react"

import type { EvidenceStance, FactRead, HypothesisKind } from "@/client"
import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import {
  CITATION_TYPE_LABELS,
  EVIDENCE_LEVEL_LABELS,
  EVIDENCE_STANCE_LABELS,
  evidenceScoreEffect,
  type FactReading,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

const STANCE_ICONS: Record<EvidenceStance, LucideIcon> = {
  supports: CirclePlusIcon,
  refutes: CircleMinusIcon,
  neutral: CircleIcon,
}

// Counted malicious support takes the high severity color, benign the
// resolved one. Everything that does not move the score stays neutral.
const COUNTED_ICON_CLASS: Record<HypothesisKind, string> = {
  malicious: getCategoryTextClass(SEVERITIES.high.color),
  benign: getCategoryTextClass(STATUSES.resolved.color),
}

/** Props for {@link FactItem}. */
export interface FactItemProps {
  fact: FactRead
  /**
   * The hypothesis whose reading of the fact leads. Without one, every
   * reading is listed under its hypothesis title.
   */
  hypothesisId?: string
  /** Every reading of the fact on the case. */
  readings: readonly FactReading[]
  /** Where the fact was cited from, shown in place of the raw citation. */
  sourceLabel?: string
}

/**
 * One fact: its neutral statement and citation, then how it was weighed.
 * Under a hypothesis its own evidence leads, and a fact weighed against
 * other hypotheses lists those readings and which one moved the case score.
 */
export function FactItem({
  fact,
  hypothesisId,
  readings,
  sourceLabel,
}: FactItemProps) {
  const own = readings.find((reading) => reading.hypothesis.id === hypothesisId)
  const others = readings.filter((reading) => reading !== own)
  const counted = readings.some((reading) => reading.evidence.counted)
  let othersLabel: string | null = null
  if (hypothesisId && others.length > 0) {
    othersLabel = `Shared with ${others.length} other ${others.length === 1 ? "hypothesis" : "hypotheses"}`
  }
  return (
    <li
      className="flex flex-col gap-1.5 py-2.5 text-xs"
      data-counted={own ? (own.evidence.counted ?? false) : counted}
      data-shared={readings.length > 1}
    >
      <div className="flex flex-col gap-0.5">
        <span>{fact.statement}</span>
        <span className="flex min-w-0 flex-wrap gap-x-3 text-muted-foreground">
          {sourceLabel ? (
            <span>{sourceLabel}</span>
          ) : (
            <span className="min-w-0 truncate">
              {CITATION_TYPE_LABELS[fact.citation.type]}{" "}
              <span className="font-mono">{fact.citation.ref}</span>
            </span>
          )}
          {fact.cited ? null : <span>Cited evidence is gone</span>}
        </span>
      </div>
      {own ? <ReadingLine reading={own} readings={readings} /> : null}
      {hypothesisId && !own ? (
        <span className="text-muted-foreground">
          Not weighed against this hypothesis
        </span>
      ) : null}
      {!hypothesisId && readings.length === 0 ? (
        <span className="text-muted-foreground">
          Not weighed against a hypothesis
        </span>
      ) : null}
      {others.length > 0 ? (
        <div className="flex flex-col gap-1.5">
          {othersLabel ? (
            <span className="flex items-center gap-1.5 text-muted-foreground">
              <SplitIcon aria-hidden className="size-3.5 shrink-0" />
              {othersLabel}
            </span>
          ) : null}
          <ul className={cn("flex flex-col gap-1.5", othersLabel && "pl-5")}>
            {others.map((reading) => (
              <li key={reading.evidence.id}>
                <ReadingLine reading={reading} readings={readings} titled />
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </li>
  )
}

function ReadingLine({
  reading,
  readings,
  titled = false,
}: {
  reading: FactReading
  readings: readonly FactReading[]
  /** Whether to name the hypothesis the reading belongs to. */
  titled?: boolean
}) {
  const { evidence, hypothesis } = reading
  const effect = evidenceScoreEffect(reading, readings)
  const StanceIcon = STANCE_ICONS[evidence.stance]
  return (
    <div className="flex flex-col gap-0.5" data-stance={evidence.stance}>
      {titled ? <span>{hypothesis.title}</span> : null}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted-foreground">
        <span className="flex items-center gap-1.5 text-foreground">
          <StanceIcon
            aria-hidden
            className={cn(
              "size-3.5 shrink-0",
              effect.counted
                ? COUNTED_ICON_CLASS[
                    evidence.counted_direction ?? hypothesis.kind
                  ]
                : "text-muted-foreground"
            )}
          />
          {EVIDENCE_STANCE_LABELS[evidence.stance]}
        </span>
        {evidence.stance === "neutral" ? null : (
          <span>{EVIDENCE_LEVEL_LABELS[evidence.level]}</span>
        )}
        <span className={cn(effect.counted && "font-medium text-foreground")}>
          {effect.label}
        </span>
      </div>
      {evidence.reasoning ? (
        <p className="text-muted-foreground">{evidence.reasoning}</p>
      ) : null}
    </div>
  )
}
