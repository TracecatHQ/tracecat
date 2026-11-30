"use client"

import { format, isValid as isValidDate } from "date-fns"
import { Check } from "lucide-react"
import { type ReactNode, useEffect, useMemo, useState } from "react"
import type { CaseDurationDefinitionRead, CaseDurationRead } from "@/client"
import { CASE_PANEL_GROUP_LABEL_CLASS } from "@/components/cases/case-panel-common"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import {
  durationBetween,
  formatDurationCompact,
  formatDurationLong,
  parseISODurationSafe,
} from "@/lib/time"

/**
 * Age past which a pill stops rendering seconds.
 *
 * Tied to `formatDurationCompact`'s two-unit window: at an hour the window is
 * "Xh Ym", so the seconds field leaves the screen and a per-second tick stops
 * changing anything. Pinned by a test in `tests/time.test.ts`.
 */
const SLOW_TICK_THRESHOLD_MS = 60 * 60 * 1000

const FAST_TICK_MS = 1000
const SLOW_TICK_MS = 30_000

function parseCaseTimestamp(value?: string | null): Date | null {
  if (!value) return null
  const date = new Date(value)
  return isValidDate(date) ? date : null
}

/** Shared so the local and UTC timestamps always read the same shape. */
const DATE_TIME_PATTERN = "MMM d yyyy '·' p"

function formatLocalDateTime(date: Date): string {
  return format(date, DATE_TIME_PATTERN)
}

const UTC_DATE_TIME_PARTS = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC",
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  hour12: true,
})

/**
 * Same shape as {@link formatLocalDateTime}, rendered in UTC.
 *
 * Assembled from `formatToParts` rather than shifting the instant by the local
 * UTC offset, because that shift lands on the wrong side of a DST transition
 * and silently reports the hour before or after the real one.
 */
function formatUtcDateTime(date: Date): string {
  const parts = new Map(
    UTC_DATE_TIME_PARTS.formatToParts(date).map((part) => [
      part.type,
      part.value,
    ])
  )
  const month = parts.get("month") ?? ""
  const day = parts.get("day") ?? ""
  const year = parts.get("year") ?? ""
  const hour = parts.get("hour") ?? ""
  const minute = parts.get("minute") ?? ""
  const dayPeriod = parts.get("dayPeriod") ?? ""
  return `${month} ${day} ${year} · ${hour}:${minute} ${dayPeriod} UTC`
}

interface CaseDurationMetric {
  id: string
  name: string
  description?: string | null
  startedAt: Date
  endedAt: Date | null
  /** Truncated value, e.g. "1d 5h". */
  displayValue: string
  /** Unabbreviated hover-card value, e.g. "1 day, 5 hours, 15 minutes". */
  preciseValue: string
  state: "ongoing" | "done"
}

/**
 * Running durations first, so the clocks still ticking sit at the top. Ties
 * keep their incoming order (`Array.prototype.sort` is stable).
 */
function compareMetrics(a: CaseDurationMetric, b: CaseDurationMetric): number {
  return Number(b.state === "ongoing") - Number(a.state === "ongoing")
}

interface CaseDurationMetricsProps {
  durations?: CaseDurationRead[]
  definitions?: CaseDurationDefinitionRead[]
  isLoading?: boolean
  className?: string
}

/**
 * The "Metrics" group of the case details rail: one entry per case duration,
 * with live elapsed time for durations that have not ended, listed first.
 * Renders nothing once loaded if the case has no durations.
 */
export function CaseDurationMetrics({
  durations,
  definitions,
  isLoading = false,
  className,
}: CaseDurationMetricsProps) {
  const [now, setNow] = useState(() => new Date())

  const definitionById = useMemo(() => {
    if (!definitions || !definitions.length)
      return new Map<string, CaseDurationDefinitionRead>()
    return new Map(definitions.map((definition) => [definition.id, definition]))
  }, [definitions])

  const metrics = useMemo<CaseDurationMetric[]>(() => {
    if (!durations || durations.length === 0) return []

    return durations
      .map<CaseDurationMetric | null>((duration) => {
        const startedAt = parseCaseTimestamp(duration.started_at)
        if (!startedAt) return null

        const endedAt = parseCaseTimestamp(duration.ended_at)
        const definition = definitionById.get(duration.definition_id)
        const name = definition?.name ?? "Duration"
        const description = definition?.description

        // Parse once, render twice: the row gets the truncated form and the
        // hover card the full one. A completed duration prefers the value the
        // backend computed, falling back to the interval it spans.
        const parts = endedAt
          ? (parseISODurationSafe(duration.duration) ??
            durationBetween(startedAt, endedAt))
          : durationBetween(startedAt, now)

        return {
          id: duration.id,
          name,
          description,
          startedAt,
          endedAt,
          displayValue: formatDurationCompact(parts),
          preciseValue: formatDurationLong(parts),
          state: endedAt ? "done" : "ongoing",
        }
      })
      .filter((item): item is CaseDurationMetric => item !== null)
      .sort(compareMetrics)
  }, [definitionById, durations, now])

  const hasOngoing = metrics.some((metric) => metric.state === "ongoing")
  // Only tick every second while some value is actually showing seconds.
  const showsSeconds = metrics.some(
    (metric) =>
      metric.state === "ongoing" &&
      now.getTime() - metric.startedAt.getTime() < SLOW_TICK_THRESHOLD_MS
  )

  useEffect(() => {
    if (!hasOngoing) {
      return
    }
    const interval = window.setInterval(
      () => setNow(new Date()),
      showsSeconds ? FAST_TICK_MS : SLOW_TICK_MS
    )
    return () => window.clearInterval(interval)
  }, [hasOngoing, showsSeconds])

  const isInitialLoad = isLoading && (!durations || durations.length === 0)
  if (!isInitialLoad && metrics.length === 0) return null

  let content: ReactNode
  if (isInitialLoad) {
    content = (
      <div className="flex flex-col gap-1">
        <Skeleton className="h-7 w-full" />
        <Skeleton className="h-7 w-full" />
      </div>
    )
  } else {
    content = (
      <div className="flex flex-col gap-1">
        {metrics.map((metric) => (
          <MetricHoverCard key={metric.id} metric={metric}>
            <div
              tabIndex={0}
              className="-mx-2 flex h-7 min-w-0 cursor-default items-center gap-2 rounded-sm px-2 outline-none transition-colors hover:bg-muted/70 focus-visible:bg-muted/70"
            >
              <span className="min-w-0 truncate text-sm text-muted-foreground">
                {metric.name}
              </span>
              {/* Trailing indicator keeps the dot and check in one column;
                  pr-6 matches the select triggers' inset, so it ends on the
                  same edge as the Properties values below. */}
              <span className="ml-auto flex shrink-0 items-center gap-1.5 pr-6 text-sm tabular-nums text-foreground">
                {metric.displayValue}
                <MetricStateIndicator state={metric.state} />
              </span>
            </div>
          </MetricHoverCard>
        ))}
      </div>
    )
  }

  return (
    <SidebarGroup className={className}>
      <SidebarGroupLabel className={CASE_PANEL_GROUP_LABEL_CLASS}>
        Metrics
      </SidebarGroupLabel>
      <SidebarGroupContent className="px-2">{content}</SidebarGroupContent>
    </SidebarGroup>
  )
}

/** Running durations get a dot; ended ones a muted check. */
function MetricStateIndicator({
  state,
}: {
  state: CaseDurationMetric["state"]
}) {
  if (state === "ongoing") {
    return (
      <span className="flex size-3 shrink-0 items-center justify-center">
        <span
          role="img"
          aria-label="Running"
          className="size-1.5 rounded-full bg-muted-foreground"
        />
      </span>
    )
  }
  return (
    <Check
      role="img"
      aria-label="Ended"
      className="size-3 shrink-0 text-muted-foreground"
    />
  )
}

function MetricHoverCard({
  metric,
  children,
}: {
  metric: CaseDurationMetric
  children: ReactNode
}) {
  return (
    <HoverCard openDelay={150} closeDelay={100}>
      <HoverCardTrigger asChild>{children}</HoverCardTrigger>
      <HoverCardContent side="left" align="start" className="w-80 p-3">
        <div className="flex flex-col gap-3">
          <div className="flex flex-col gap-0.5">
            <p className="truncate text-sm font-medium text-foreground">
              {metric.name}
            </p>
            {metric.description ? (
              <p className="text-xs text-muted-foreground">
                {metric.description}
              </p>
            ) : null}
          </div>
          <dl className="grid grid-cols-[4.5rem_1fr] gap-x-3 gap-y-2 text-xs">
            <dt className="text-muted-foreground">
              {metric.state === "ongoing" ? "Elapsed" : "Duration"}
            </dt>
            <dd className="text-foreground">{metric.preciseValue}</dd>
            <dt className="text-muted-foreground">Started</dt>
            <dd>
              <MetricTimestamp date={metric.startedAt} />
            </dd>
            <dt className="text-muted-foreground">Ended</dt>
            <dd>
              {metric.endedAt ? (
                <MetricTimestamp date={metric.endedAt} />
              ) : (
                <span className="text-muted-foreground">Running</span>
              )}
            </dd>
          </dl>
        </div>
      </HoverCardContent>
    </HoverCard>
  )
}

function MetricTimestamp({ date }: { date: Date }) {
  return (
    <span className="flex flex-col">
      <span className="text-foreground">{formatLocalDateTime(date)}</span>
      <span className="text-muted-foreground">{formatUtcDateTime(date)}</span>
    </span>
  )
}
