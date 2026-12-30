"use client"

import type { ReactNode } from "react"
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  Line,
  LineChart,
  XAxis,
} from "recharts"
import type {
  TriageEvalBucket,
  TriageEvalMetricsRead,
  TriageFunnelRead,
} from "@/client"
import {
  type ChartConfig,
  ChartContainer,
  ChartTooltip,
  ChartTooltipContent,
} from "@/components/ui/chart"
import { BPS_SCALE, formatBps, formatDuration } from "@/lib/triage"

const DAY_MS = 86_400_000

const PRIMARY = "hsl(var(--primary))"
const PRIMARY_LIGHT = "hsl(var(--primary) / 0.35)"
const NEUTRAL = "hsl(var(--muted-foreground) / 0.2)"

/** The UTC window the evals page covers: whole days ending with today. */
export interface EvalRange {
  start: string
  end: string
}

/** The window of the last `days` UTC days, today included. */
export function evalRange(days: number, now: Date = new Date()): EvalRange {
  const end = Math.floor(now.getTime() / DAY_MS) * DAY_MS + DAY_MS
  return {
    start: new Date(end - days * DAY_MS).toISOString(),
    end: new Date(end).toISOString(),
  }
}

/** One chart point per UTC day of the range; days without triaged cases are empty. */
interface DayPoint {
  day: string
  accuracy: number | null
  precision: number | null
  recall: number | null
  upheld: number
  overridden: number
  none: number
  seconds: number | null
}

/** Spreads the daily buckets over every day of the range, oldest first. */
export function dayPoints(
  series: TriageEvalBucket[],
  range: EvalRange
): DayPoint[] {
  const byDay = new Map(series.map((bucket) => [bucket.day, bucket]))
  const points: DayPoint[] = []
  const end = new Date(range.end).getTime()
  for (let at = new Date(range.start).getTime(); at < end; at += DAY_MS) {
    const day = new Date(at).toISOString().slice(0, 10)
    const bucket = byDay.get(day)
    points.push({
      day,
      accuracy: bucket?.accuracy_bps ?? null,
      precision: bucket?.precision_bps ?? null,
      recall: bucket?.recall_bps ?? null,
      upheld: bucket?.agent_verdict_upheld ?? 0,
      overridden: bucket?.agent_verdict_overridden ?? 0,
      none: bucket?.no_agent_verdict ?? 0,
      seconds: bucket?.median_time_to_verdict_seconds ?? null,
    })
  }
  return points
}

function formatDay(day: string): string {
  const date = new Date(`${day}T00:00:00Z`)
  return Number.isNaN(date.getTime())
    ? day
    : date.toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        timeZone: "UTC",
      })
}

function signed(value: number, digits: number): string {
  const text = Math.abs(value).toFixed(digits).replace(/\.0+$/, "")
  if (value > 0) {
    return `+${text}`
  }
  return value < 0 ? `-${text}` : text
}

/** The change of a rate against the previous period, in percentage points. */
export function pointsDelta(
  current: number | null | undefined,
  previous: number | null | undefined
): string | null {
  if (
    current === null ||
    current === undefined ||
    previous === null ||
    previous === undefined
  ) {
    return null
  }
  return `${signed(((current - previous) / BPS_SCALE) * 100, 1)} pts`
}

/** The relative change of a quantity against the previous period. */
export function percentDelta(
  current: number | null | undefined,
  previous: number | null | undefined
): string | null {
  if (current === null || current === undefined || !previous) {
    return null
  }
  return `${signed(((current - previous) / previous) * 100, 0)}%`
}

function bpsTooltip(value: unknown): string {
  return typeof value === "number" ? formatBps(value) : ""
}

function Widget({
  title,
  aside,
  asideTitle,
  value,
  emptyHint,
  children,
}: {
  title: string
  /** The small text at the top right: a delta or a caption. */
  aside: string | null
  asideTitle?: string
  /** The big current value; null renders the empty state instead of a chart. */
  value: ReactNode | null
  /** What the widget needs before it can show a value. */
  emptyHint: string
  children: ReactNode
}) {
  return (
    <section
      aria-label={title}
      className="flex min-w-0 flex-col gap-2 border-r px-4 py-3 last:border-r-0"
    >
      <div className="flex items-baseline justify-between gap-2">
        <h2 className="truncate text-xs text-muted-foreground">{title}</h2>
        {value !== null && aside ? (
          <span
            className="shrink-0 text-xs tabular-nums text-muted-foreground"
            title={asideTitle}
          >
            {aside}
          </span>
        ) : null}
      </div>
      {value === null ? (
        <div className="flex h-[92px] flex-col gap-1">
          <span className="text-sm text-muted-foreground">No data yet</span>
          <span className="text-xs text-muted-foreground/70">{emptyHint}</span>
        </div>
      ) : (
        <>
          <div className="text-xl font-medium tabular-nums">{value}</div>
          {children}
        </>
      )}
    </section>
  )
}

const CHART_CLASS = "aspect-auto h-14 w-full"
const CHART_MARGIN = { top: 4, right: 0, bottom: 0, left: 0 }

const ACCURACY_CONFIG = {
  accuracy: { label: "Accuracy", color: PRIMARY },
} satisfies ChartConfig

const PRECISION_RECALL_CONFIG = {
  precision: { label: "Precision", color: PRIMARY },
  recall: { label: "Recall", color: "hsl(var(--primary) / 0.6)" },
} satisfies ChartConfig

const VERDICT_CONFIG = {
  upheld: { label: "Agent verdict upheld", color: PRIMARY },
  overridden: { label: "Agent verdict overridden", color: PRIMARY_LIGHT },
  none: { label: "No agent verdict", color: NEUTRAL },
} satisfies ChartConfig

const TIME_CONFIG = {
  seconds: { label: "Median time to verdict", color: PRIMARY },
} satisfies ChartConfig

function DayAxis() {
  return <XAxis dataKey="day" hide />
}

/** Props for {@link EvalWidgets}. */
export interface EvalWidgetsProps {
  metrics: TriageEvalMetricsRead
  range: EvalRange
  /** Days in the range, named in the delta's hover text. */
  days: number
}

/**
 * The four eval widgets: accuracy, precision and recall, verdict set by
 * agent, and median time to verdict. Each shows the value over the range, the
 * change against the range before it, and one point per day.
 */
export function EvalWidgets({ metrics, range, days }: EvalWidgetsProps) {
  const points = dayPoints(metrics.series, range)
  const previous = metrics.previous
  const versus = `Compared with the previous ${days} days`
  const reviewedHint =
    "Needs cases an analyst has closed or given a different verdict."
  const overrideRate = metrics.agent_verdict_override_rate_bps

  return (
    <div
      aria-label="Eval metrics"
      className="mx-4 mt-3 grid shrink-0 grid-cols-4 rounded-lg border"
    >
      <Widget
        title="Accuracy"
        aside={pointsDelta(metrics.accuracy_bps, previous?.accuracy_bps)}
        asideTitle={versus}
        value={
          metrics.accuracy_bps === null ? null : formatBps(metrics.accuracy_bps)
        }
        emptyHint={reviewedHint}
      >
        <ChartContainer config={ACCURACY_CONFIG} className={CHART_CLASS}>
          <AreaChart data={points} margin={CHART_MARGIN}>
            <DayAxis />
            <ChartTooltip
              content={
                <ChartTooltipContent
                  labelFormatter={formatDay}
                  valueFormatter={bpsTooltip}
                />
              }
            />
            <Area
              dataKey="accuracy"
              type="monotone"
              connectNulls
              stroke="var(--color-accuracy)"
              strokeWidth={1.5}
              fill="var(--color-accuracy)"
              fillOpacity={0.15}
              dot={points.length <= 31 ? { r: 1.5 } : false}
              isAnimationActive={false}
            />
          </AreaChart>
        </ChartContainer>
      </Widget>

      <Widget
        title="Precision and recall"
        aside={pointsDelta(metrics.precision_bps, previous?.precision_bps)}
        asideTitle={`Precision. ${versus}`}
        value={
          metrics.precision_bps === null &&
          metrics.recall_bps === null ? null : (
            <span className="flex items-baseline gap-1.5">
              <span title="Precision">{formatBps(metrics.precision_bps)}</span>
              <span className="text-sm font-normal text-muted-foreground">
                / <span title="Recall">{formatBps(metrics.recall_bps)}</span>{" "}
                recall
              </span>
            </span>
          )
        }
        emptyHint="Needs reviewed cases with a true positive verdict."
      >
        <ChartContainer
          config={PRECISION_RECALL_CONFIG}
          className={CHART_CLASS}
        >
          <LineChart data={points} margin={CHART_MARGIN}>
            <DayAxis />
            <ChartTooltip
              content={
                <ChartTooltipContent
                  labelFormatter={formatDay}
                  valueFormatter={bpsTooltip}
                />
              }
            />
            <Line
              dataKey="precision"
              type="monotone"
              connectNulls
              stroke="var(--color-precision)"
              strokeWidth={1.5}
              dot={points.length <= 31 ? { r: 1.5 } : false}
              isAnimationActive={false}
            />
            <Line
              dataKey="recall"
              type="monotone"
              connectNulls
              stroke="var(--color-recall)"
              strokeWidth={1.5}
              strokeDasharray="3 3"
              dot={points.length <= 31 ? { r: 1.5 } : false}
              isAnimationActive={false}
            />
          </LineChart>
        </ChartContainer>
      </Widget>

      <Widget
        title="Verdict set by agent"
        aside={
          overrideRate === null
            ? null
            : `${formatBps(overrideRate, 0)} overridden`
        }
        asideTitle="Agent verdicts an analyst changed"
        value={
          metrics.agent_verdict_rate_bps === null
            ? null
            : formatBps(metrics.agent_verdict_rate_bps, 0)
        }
        emptyHint="Needs cases the triage agent has scored."
      >
        <ChartContainer config={VERDICT_CONFIG} className={CHART_CLASS}>
          <BarChart data={points} margin={CHART_MARGIN} barCategoryGap={1}>
            <DayAxis />
            <ChartTooltip
              content={<ChartTooltipContent labelFormatter={formatDay} />}
            />
            <Bar
              dataKey="upheld"
              stackId="verdict"
              fill="var(--color-upheld)"
              isAnimationActive={false}
            />
            <Bar
              dataKey="overridden"
              stackId="verdict"
              fill="var(--color-overridden)"
              isAnimationActive={false}
            />
            <Bar
              dataKey="none"
              stackId="verdict"
              fill="var(--color-none)"
              isAnimationActive={false}
            />
          </BarChart>
        </ChartContainer>
      </Widget>

      <Widget
        title="Median time to verdict"
        aside={percentDelta(
          metrics.median_time_to_verdict_seconds,
          previous?.median_time_to_verdict_seconds
        )}
        asideTitle={versus}
        value={
          metrics.median_time_to_verdict_seconds === null
            ? null
            : formatDuration(metrics.median_time_to_verdict_seconds)
        }
        emptyHint="Needs cases the triage agent has scored."
      >
        <ChartContainer config={TIME_CONFIG} className={CHART_CLASS}>
          <AreaChart data={points} margin={CHART_MARGIN}>
            <DayAxis />
            <ChartTooltip
              content={
                <ChartTooltipContent
                  labelFormatter={formatDay}
                  valueFormatter={(value) =>
                    typeof value === "number" ? formatDuration(value) : ""
                  }
                />
              }
            />
            <Area
              dataKey="seconds"
              type="monotone"
              connectNulls
              stroke="var(--color-seconds)"
              strokeWidth={1.5}
              fill="var(--color-seconds)"
              fillOpacity={0.15}
              dot={points.length <= 31 ? { r: 1.5 } : false}
              isAnimationActive={false}
            />
          </AreaChart>
        </ChartContainer>
      </Widget>
    </div>
  )
}

const FUNNEL_CONFIG = {
  count: { label: "Cases", color: PRIMARY },
} satisfies ChartConfig

/** One funnel stage: its count and what the cases that left before it are. */
interface FunnelStage {
  stage: string
  count: number
  /** Names the cases of the previous stage that did not reach this one. */
  dropLabel: string | null
}

/** The funnel stages in order; each is a subset of the one before it. */
export function funnelStages(funnel: TriageFunnelRead): FunnelStage[] {
  return [
    { stage: "Cases created", count: funnel.cases, dropLabel: null },
    { stage: "Triaged", count: funnel.triaged, dropLabel: "not triaged" },
    {
      stage: "Verdict set by agent",
      count: funnel.verdict_by_agent,
      dropLabel: "left for review",
    },
    {
      stage: "Auto-closed",
      count: funnel.auto_closed,
      dropLabel: "not auto-closed",
    },
    {
      stage: "Verdict upheld",
      count: funnel.verdict_upheld,
      dropLabel: "overridden",
    },
  ]
}

function ratioBps(part: number, whole: number): number | null {
  return whole > 0 ? Math.round((part / whole) * BPS_SCALE) : null
}

/**
 * The triage funnel under the widgets: cases created, triaged, given a
 * verdict by the agent, auto-closed, and still upheld, with how many cases
 * dropped off before each stage.
 */
export function EvalFunnel({ funnel }: { funnel: TriageFunnelRead }) {
  const stages = funnelStages(funnel)
  return (
    <section
      aria-label="Triage funnel"
      className="mx-4 mt-3 shrink-0 overflow-hidden rounded-lg border"
    >
      {funnel.cases === 0 ? (
        <div className="flex flex-col gap-1 px-4 py-3">
          <h2 className="text-xs text-muted-foreground">Triage funnel</h2>
          <span className="text-sm text-muted-foreground">No data yet</span>
          <span className="text-xs text-muted-foreground/70">
            No cases were created in this range.
          </span>
        </div>
      ) : (
        <>
          <ol className="grid grid-cols-5">
            {stages.map((stage, index) => {
              const before = stages[index - 1]
              const dropped = before ? before.count - stage.count : 0
              return (
                <li
                  key={stage.stage}
                  className="flex min-w-0 flex-col gap-0.5 px-4 pt-3"
                >
                  <span className="truncate text-xs text-muted-foreground">
                    {stage.stage}
                  </span>
                  <span className="flex items-baseline gap-2">
                    <span className="text-base font-medium tabular-nums">
                      {stage.count.toLocaleString()}
                    </span>
                    {index > 0 ? (
                      <span className="text-xs tabular-nums text-muted-foreground">
                        {formatBps(ratioBps(stage.count, funnel.cases), 0)}
                      </span>
                    ) : null}
                  </span>
                  <span className="h-4 truncate text-xs tabular-nums text-muted-foreground">
                    {before && stage.dropLabel
                      ? `-${dropped.toLocaleString()} ${stage.dropLabel}`
                      : null}
                  </span>
                </li>
              )
            })}
          </ol>
          <ChartContainer
            config={FUNNEL_CONFIG}
            className="aspect-auto mt-1 h-20 w-full"
          >
            <BarChart
              data={stages}
              margin={{ top: 4, right: 16, bottom: 0, left: 16 }}
              barCategoryGap={8}
            >
              <XAxis dataKey="stage" hide />
              <ChartTooltip content={<ChartTooltipContent />} />
              <Bar
                dataKey="count"
                fill="var(--color-count)"
                radius={[3, 3, 0, 0]}
                isAnimationActive={false}
              />
            </BarChart>
          </ChartContainer>
        </>
      )}
    </section>
  )
}
