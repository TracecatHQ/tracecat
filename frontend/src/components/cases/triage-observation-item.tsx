"use client"

import { ArrowDownIcon, ArrowUpIcon } from "lucide-react"

import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import {
  CITATION_TYPE_LABELS,
  EVIDENCE_LEVEL_LABELS,
  MITRE_TACTIC_LABELS,
  OBSERVATION_DIRECTION_LABELS,
  type ObservationDirection,
  type ObservationRead,
  uncountedReason,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

// Malicious evidence takes the high severity color, benign the resolved one.
const DIRECTION_CLASS: Record<ObservationDirection, string> = {
  supports_malicious: getCategoryTextClass(SEVERITIES.high.color),
  supports_benign: getCategoryTextClass(STATUSES.resolved.color),
  refutes: "text-muted-foreground",
  neutral: "text-muted-foreground",
}

/** Props for {@link ObservationItem}. */
export interface ObservationItemProps {
  observation: ObservationRead
  /** Every observation on the case: the engine dedupes across hypotheses. */
  siblings: readonly ObservationRead[]
  /** The result row the observation cites, shown in place of the citation. */
  rowLabel?: string
}

/**
 * One observation with its direction, level, tactic and citation. An
 * observation the engine did not count is muted and says why.
 */
export function ObservationItem({
  observation,
  siblings,
  rowLabel,
}: ObservationItemProps) {
  const reason = uncountedReason(observation, siblings)
  const DirectionIcon =
    observation.direction === "supports_malicious" ? ArrowUpIcon : ArrowDownIcon
  return (
    <li
      className={cn(
        "flex flex-col gap-1 rounded-md bg-muted/40 px-2.5 py-2 text-xs",
        reason && "opacity-60"
      )}
      data-counted={observation.counted}
    >
      <span
        className={cn(reason && "line-through decoration-muted-foreground/50")}
      >
        {observation.summary}
      </span>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted-foreground">
        <span className="flex items-center gap-1">
          <DirectionIcon
            aria-hidden
            className={cn(
              "size-3.5 shrink-0",
              !reason && DIRECTION_CLASS[observation.direction]
            )}
          />
          {OBSERVATION_DIRECTION_LABELS[observation.direction]}
        </span>
        <span>{EVIDENCE_LEVEL_LABELS[observation.level]}</span>
        {observation.mitre_tactic ? (
          <span>
            {MITRE_TACTIC_LABELS[observation.mitre_tactic]}
            {observation.mitre_technique ? (
              <span className="font-mono"> {observation.mitre_technique}</span>
            ) : null}
          </span>
        ) : null}
        {rowLabel ? (
          <span>{rowLabel}</span>
        ) : (
          <span className="min-w-0 truncate">
            {CITATION_TYPE_LABELS[observation.citation.type]}{" "}
            <span className="font-mono">{observation.citation.ref}</span>
          </span>
        )}
        <span className={cn(!reason && "font-medium text-foreground")}>
          {reason ?? "Counted"}
        </span>
      </div>
    </li>
  )
}
