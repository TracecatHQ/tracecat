"use client"

import type { RelativeTimeUnit } from "@/client"
import {
  useCaseTriageFunnel,
  useCaseTriageSettings,
} from "@/hooks/use-case-triage"
import {
  type CaseDateFilterValue,
  presetToWindow,
  toEndOfDay,
} from "@/lib/case-query"
import { formatBps } from "@/lib/triage"

const UNIT_MS: Record<RelativeTimeUnit, number> = {
  hour: 3_600_000,
  day: 86_400_000,
  week: 7 * 86_400_000,
  month: 30 * 86_400_000,
}

/** Fills of the funnel bands, widest stage first. */
const BAND_FILLS = ["#6E7ED8", "#98A4E4", "#C9D0F1"] as const

const BAND_WIDTH = 400
const BAND_HEIGHT = 56
const MIN_BAND_HEIGHT = 4

/**
 * Turns the cases list's created-at filter into the window the funnel counts
 * over. Returns open bounds when the filter is off.
 */
export function triageRangeFromDateFilter(
  filter: CaseDateFilterValue,
  now: Date = new Date()
): { start: string | null; end: string | null } {
  if (filter.type === "range") {
    return {
      start: filter.value.from?.toISOString() ?? null,
      end: filter.value.to ? toEndOfDay(filter.value.to).toISOString() : null,
    }
  }
  const window = presetToWindow(filter.value)
  if (!window) {
    return { start: null, end: null }
  }
  const unitMs = UNIT_MS[window.unit]
  // Round to the minute so the query key is stable between renders.
  const startMs =
    Math.floor((now.getTime() - window.amount * unitMs) / 60_000) * 60_000
  return { start: new Date(startMs).toISOString(), end: null }
}

function share(part: number, whole: number): number | null {
  return whole > 0 ? Math.round((part / whole) * 10_000) : null
}

/** Props for {@link TriageFunnel}. */
export interface TriageFunnelProps {
  workspaceId: string
  /** The cases list's created-at filter, so the funnel covers the same cases. */
  createdFilter: CaseDateFilterValue
}

/**
 * The triage funnel above the cases table: how many cases came in, how many
 * the agent gave a verdict, and how many it closed or left for review.
 * Renders nothing while the workspace has no triage agent.
 */
export function TriageFunnel({
  workspaceId,
  createdFilter,
}: TriageFunnelProps) {
  const { triageSettings } = useCaseTriageSettings(workspaceId)
  const enabled = Boolean(triageSettings?.agent_preset_id)
  const { funnel } = useCaseTriageFunnel({
    workspaceId,
    range: triageRangeFromDateFilter(createdFilter),
    enabled,
  })

  if (!enabled || !funnel) {
    return null
  }

  const stages = [
    { label: "Cases", value: funnel.cases, detail: null },
    {
      label: "Verdict by agent",
      value: funnel.verdict_by_agent,
      detail: `${funnel.overridden} overridden`,
    },
    {
      label: "Auto-closed",
      value: funnel.auto_closed,
      detail: `${funnel.needs_review} ${funnel.needs_review === 1 ? "needs" : "need"} review`,
    },
  ]
  const heights = stages.map((stage) =>
    funnel.cases > 0
      ? Math.max(MIN_BAND_HEIGHT, (stage.value / funnel.cases) * BAND_HEIGHT)
      : MIN_BAND_HEIGHT
  )

  return (
    <section
      aria-label="Triage funnel"
      className="mx-4 mt-3 shrink-0 overflow-hidden rounded-lg border"
    >
      <div className="grid grid-cols-3">
        {stages.map((stage, index) => (
          <div key={stage.label} className="flex flex-col gap-0.5 px-4 pt-3">
            <span className="text-xs text-muted-foreground">{stage.label}</span>
            <span className="flex items-baseline gap-2">
              <span className="text-base font-medium tabular-nums">
                {stage.value.toLocaleString()}
              </span>
              {index > 0 ? (
                <span className="text-xs tabular-nums text-muted-foreground">
                  {formatBps(share(stage.value, funnel.cases), 0)}
                </span>
              ) : null}
              {stage.detail ? (
                <span className="text-xs tabular-nums text-muted-foreground">
                  {stage.detail}
                </span>
              ) : null}
            </span>
          </div>
        ))}
      </div>
      <svg
        aria-hidden="true"
        viewBox={`0 0 ${BAND_WIDTH * stages.length} ${BAND_HEIGHT}`}
        preserveAspectRatio="none"
        className="mt-2 block h-14 w-full"
      >
        {stages.map((stage, index) => {
          const left = index * BAND_WIDTH
          const right = left + BAND_WIDTH
          const from = heights[index] ?? MIN_BAND_HEIGHT
          const to = heights[index + 1] ?? from
          const mid = BAND_HEIGHT / 2
          return (
            <path
              key={stage.label}
              d={`M${left},${mid - from / 2} L${right},${mid - to / 2} L${right},${mid + to / 2} L${left},${mid + from / 2} Z`}
              fill={BAND_FILLS[index]}
              stroke="hsl(var(--background))"
              strokeWidth={2}
            />
          )
        })}
      </svg>
    </section>
  )
}
