"use client"

import { InfoIcon } from "lucide-react"
import type { ReactNode } from "react"
import { Bar, BarChart, Line, LineChart, XAxis } from "recharts"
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
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { BPS_SCALE, formatBps, formatDuration } from "@/lib/triage"

const DAY_MS = 86_400_000

const PRIMARY = "hsl(var(--primary))"
const PRIMARY_TINT = "hsl(var(--primary) / 0.55)"
const NEUTRAL = "hsl(var(--muted-foreground) / 0.18)"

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
  escalationRecall: number | null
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
      escalationRecall: bucket?.escalation_recall_bps ?? null,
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

const REVIEWED_DEFINITION =
  "A case is reviewed once an analyst changed its verdict, or closed it without auto-close."

/** What each widget and the funnel measure, shown behind the info icon. */
export const EVAL_DEFINITIONS = {
  accuracy: `Share of reviewed cases where the agent's verdict matched the final verdict. ${REVIEWED_DEFINITION}`,
  recall: `Share of real attacks the agent caught: reviewed cases where the agent and the final verdict are both true positive, out of reviewed cases whose final verdict is true positive. ${REVIEWED_DEFINITION}`,
  escalationRecall: `Share of cases finally judged malicious that the engine called true positive or suspicious. Precision is the share of those calls that were finally judged malicious. Benign is the number and share of finally benign cases the engine escalated. ${REVIEWED_DEFINITION}`,
  verdict:
    "Share of triaged cases where the agent reached a benign or true positive verdict, rather than unknown or suspicious. Bars split each day into verdicts that stood, verdicts an analyst overrode, and cases with no agent verdict.",
  time: "Median time from the start of a case's first triage run to its first score. Later re-runs do not count.",
  funnel:
    "Cases created in the range, and how many reach each stage. Triaged: the agent run scored the case. Verdict set by agent: the verdict is benign or true positive. Auto-closed: an auto-close rule closed the case. Verdict upheld: no analyst overrode the verdict. Each stage is a subset of the one before it.",
} as const

function Definition({ title, text }: { title: string; text: string }) {
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={`What ${title} means`}
            className="shrink-0 rounded-sm text-muted-foreground/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          >
            <InfoIcon className="size-3" />
          </button>
        </TooltipTrigger>
        <TooltipContent className="max-w-[280px] text-xs font-normal leading-relaxed">
          {text}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

function Widget({
  title,
  definition,
  delta,
  deltaTitle,
  value,
  emptyHint,
  detail,
  children,
}: {
  title: string
  definition: string
  /** The change against the previous period, at the top right. */
  delta: string | null
  deltaTitle: string
  /** The value over the whole range; null renders the empty state instead of a chart. */
  value: string | null
  /** What the widget needs before it can show a value. */
  emptyHint: string
  /** Related figures, one short line each, beside the value. */
  detail?: string[]
  children: ReactNode
}) {
  return (
    <section
      aria-label={title}
      className="flex min-w-0 flex-col gap-2 border-r px-4 py-3 first:pl-[18px] last:border-r-0"
    >
      <div className="flex items-center gap-1.5">
        <h2 className="truncate text-xs text-muted-foreground">{title}</h2>
        <Definition title={title} text={definition} />
        {value !== null && delta ? (
          <span
            className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground"
            title={deltaTitle}
          >
            {delta}
          </span>
        ) : null}
      </div>
      {value === null ? (
        <div className="flex h-[116px] flex-col gap-1">
          <span className="text-sm text-muted-foreground">No data yet</span>
          <span className="text-xs text-muted-foreground/70">{emptyHint}</span>
        </div>
      ) : (
        <>
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="shrink-0 text-xl font-medium tabular-nums">
              {value}
            </span>
            {detail && detail.length > 0 ? (
              <span className="flex min-w-0 flex-col text-[11px] leading-[14px] tabular-nums text-muted-foreground">
                {detail.map((line) => (
                  <span key={line}>{line}</span>
                ))}
              </span>
            ) : null}
          </div>
          {children}
        </>
      )}
    </section>
  )
}

const LONE_DOT = { r: 2, strokeWidth: 0, fill: PRIMARY }
const CHART_CLASS = "aspect-auto h-20 w-full"
const CHART_MARGIN = { top: 4, right: 12, bottom: 0, left: 12 }

const ACCURACY_CONFIG = {
  accuracy: { label: "Accuracy", color: PRIMARY },
} satisfies ChartConfig

const RECALL_CONFIG = {
  recall: { label: "Recall", color: PRIMARY },
} satisfies ChartConfig

const ESCALATION_RECALL_CONFIG = {
  escalationRecall: { label: "Escalation recall", color: PRIMARY },
} satisfies ChartConfig

const VERDICT_CONFIG = {
  upheld: { label: "Agent verdict upheld", color: PRIMARY },
  overridden: { label: "Agent verdict overridden", color: PRIMARY_TINT },
  none: { label: "No agent verdict", color: NEUTRAL },
} satisfies ChartConfig

const TIME_CONFIG = {
  seconds: { label: "Median time to verdict", color: PRIMARY },
} satisfies ChartConfig

/** The first, middle and last day of the range, as x-axis ticks. */
export function dayTicks(points: { day: string }[]): string[] {
  if (points.length === 0) {
    return []
  }
  const indexes = [0, Math.floor((points.length - 1) / 2), points.length - 1]
  return [...new Set(indexes.map((index) => points[index].day))]
}

const AXIS_TICK = { fontSize: 10, fill: "hsl(var(--muted-foreground))" }

function dayAxis(points: { day: string }[]) {
  return (
    <XAxis
      dataKey="day"
      ticks={dayTicks(points)}
      tickFormatter={formatDay}
      tick={AXIS_TICK}
      tickLine={false}
      axisLine={false}
      tickMargin={4}
      height={18}
      interval="preserveStartEnd"
    />
  )
}

function durationTooltip(value: unknown): string {
  return typeof value === "number" ? formatDuration(value) : ""
}

/**
 * A line needs two values to draw. A range with one value shows that value
 * as a single point so the chart is not blank.
 */
function lonePoint(
  points: DayPoint[],
  dataKey: "accuracy" | "recall" | "escalationRecall" | "seconds"
): boolean {
  return points.filter((point) => point[dataKey] !== null).length === 1
}

/** A daily rate as one line, joined across days without a value. */
function RateLine({
  points,
  dataKey,
  config,
}: {
  points: DayPoint[]
  dataKey: "accuracy" | "recall" | "escalationRecall"
  config: ChartConfig
}) {
  return (
    <ChartContainer config={config} className={CHART_CLASS}>
      <LineChart data={points} margin={CHART_MARGIN}>
        {dayAxis(points)}
        <ChartTooltip
          content={
            <ChartTooltipContent
              labelFormatter={formatDay}
              valueFormatter={bpsTooltip}
            />
          }
        />
        <Line
          dataKey={dataKey}
          type="monotone"
          stroke={`var(--color-${dataKey})`}
          strokeWidth={1.5}
          dot={lonePoint(points, dataKey) ? LONE_DOT : false}
          activeDot={false}
          connectNulls
          isAnimationActive={false}
        />
      </LineChart>
    </ChartContainer>
  )
}

/**
 * Escalation precision and the benign cases the engine escalated, one line
 * each; empty when the range has neither figure.
 */
export function escalationDetail(
  totals: Pick<
    TriageEvalMetricsRead,
    "escalation_precision_bps" | "escalated_benign" | "escalated_benign_bps"
  >
): string[] {
  const parts: string[] = []
  if (totals.escalation_precision_bps !== null) {
    parts.push(`Precision ${formatBps(totals.escalation_precision_bps, 0)}`)
  }
  if (totals.escalated_benign_bps !== null) {
    parts.push(
      `${totals.escalated_benign.toLocaleString()} benign (${formatBps(totals.escalated_benign_bps, 0)})`
    )
  }
  return parts
}

/** Props for {@link EvalWidgets}. */
export interface EvalWidgetsProps {
  metrics: TriageEvalMetricsRead
  range: EvalRange
  /** Days in the range, named in the delta's hover text. */
  days: number
}

/**
 * The five eval widgets: accuracy, recall, escalation recall, verdict set by
 * agent, and median time to verdict. Each shows the value over the whole range, the change
 * against the range before it, and one bar or point per day.
 */
export function EvalWidgets({ metrics, range, days }: EvalWidgetsProps) {
  const points = dayPoints(metrics.series, range)
  const previous = metrics.previous
  const versus = `Compared with the previous ${days} days`
  const reviewedHint =
    "Needs cases an analyst has closed or given a different verdict."

  return (
    <div
      aria-label="Eval metrics"
      className="grid shrink-0 grid-cols-5 border-b"
    >
      <Widget
        title="Accuracy"
        definition={EVAL_DEFINITIONS.accuracy}
        delta={pointsDelta(metrics.accuracy_bps, previous?.accuracy_bps)}
        deltaTitle={versus}
        value={
          metrics.accuracy_bps === null ? null : formatBps(metrics.accuracy_bps)
        }
        emptyHint={reviewedHint}
      >
        <RateLine points={points} dataKey="accuracy" config={ACCURACY_CONFIG} />
      </Widget>

      <Widget
        title="Recall"
        definition={EVAL_DEFINITIONS.recall}
        delta={pointsDelta(metrics.recall_bps, previous?.recall_bps)}
        deltaTitle={versus}
        value={
          metrics.recall_bps === null ? null : formatBps(metrics.recall_bps)
        }
        emptyHint="Needs reviewed cases with a true positive final verdict."
      >
        <RateLine points={points} dataKey="recall" config={RECALL_CONFIG} />
      </Widget>

      <Widget
        title="Escalation recall"
        definition={EVAL_DEFINITIONS.escalationRecall}
        delta={pointsDelta(
          metrics.escalation_recall_bps,
          previous?.escalation_recall_bps
        )}
        deltaTitle={versus}
        value={
          metrics.escalation_recall_bps === null
            ? null
            : formatBps(metrics.escalation_recall_bps)
        }
        emptyHint="Needs reviewed cases with a true positive final verdict."
        detail={escalationDetail(metrics)}
      >
        <RateLine
          points={points}
          dataKey="escalationRecall"
          config={ESCALATION_RECALL_CONFIG}
        />
      </Widget>

      <Widget
        title="Verdict set by agent"
        definition={EVAL_DEFINITIONS.verdict}
        delta={pointsDelta(
          metrics.agent_verdict_rate_bps,
          previous?.agent_verdict_rate_bps
        )}
        deltaTitle={versus}
        value={
          metrics.agent_verdict_rate_bps === null
            ? null
            : formatBps(metrics.agent_verdict_rate_bps, 0)
        }
        emptyHint="Needs cases the triage agent has scored."
      >
        <ChartContainer config={VERDICT_CONFIG} className={CHART_CLASS}>
          <BarChart data={points} margin={CHART_MARGIN} barCategoryGap={1}>
            {dayAxis(points)}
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
        definition={EVAL_DEFINITIONS.time}
        delta={percentDelta(
          metrics.median_time_to_verdict_seconds,
          previous?.median_time_to_verdict_seconds
        )}
        deltaTitle={versus}
        value={
          metrics.median_time_to_verdict_seconds === null
            ? null
            : formatDuration(metrics.median_time_to_verdict_seconds)
        }
        emptyHint="Needs cases the triage agent has scored."
      >
        <ChartContainer config={TIME_CONFIG} className={CHART_CLASS}>
          <LineChart data={points} margin={CHART_MARGIN}>
            {dayAxis(points)}
            <ChartTooltip
              content={
                <ChartTooltipContent
                  labelFormatter={formatDay}
                  valueFormatter={durationTooltip}
                />
              }
            />
            <Line
              dataKey="seconds"
              type="monotone"
              stroke="var(--color-seconds)"
              strokeWidth={1.5}
              dot={lonePoint(points, "seconds") ? LONE_DOT : false}
              activeDot={false}
              connectNulls
              isAnimationActive={false}
            />
          </LineChart>
        </ChartContainer>
      </Widget>
    </div>
  )
}

/** One funnel stage and its count. */
interface FunnelStage {
  stage: string
  count: number
}

/** The funnel stages in order; each is a subset of the one before it. */
export function funnelStages(funnel: TriageFunnelRead): FunnelStage[] {
  return [
    { stage: "Cases created", count: funnel.cases },
    { stage: "Triaged", count: funnel.triaged },
    { stage: "Verdict set by agent", count: funnel.verdict_by_agent },
    { stage: "Auto-closed", count: funnel.auto_closed },
    { stage: "Verdict upheld", count: funnel.verdict_upheld },
  ]
}

/** The change of a stage against the one before it, like "-97%"; null when nothing dropped. */
export function stageDrop(count: number, before: number): string | null {
  if (before <= 0 || count >= before) {
    return null
  }
  return `-${Math.round((1 - count / before) * 100)}%`
}

const BAND_WIDTH = 1000
const BAND_HEIGHT = 100
/** Thinnest band drawn, so a tiny stage stays a visible line. */
const BAND_MIN_HEIGHT = 2
/** Half the width of the curve between two stages, as a share of a column. */
const BAND_CURVE = 0.22

/**
 * The outline of the funnel band: one flat run per stage, as tall as the
 * stage's share of the first, joined by S-curves centred on the dividers.
 */
export function funnelBandPath(counts: number[]): string {
  if (counts.length === 0) {
    return ""
  }
  const largest = Math.max(...counts, 1)
  const column = BAND_WIDTH / counts.length
  const curve = column * BAND_CURVE
  const middle = BAND_HEIGHT / 2
  const halves = counts.map(
    (count) => Math.max(BAND_MIN_HEIGHT, (count / largest) * BAND_HEIGHT) / 2
  )
  const edge = (sign: 1 | -1, reverse: boolean): string => {
    const y = (index: number) => (middle + sign * halves[index]).toFixed(2)
    const parts: string[] = []
    if (reverse) {
      for (let index = counts.length - 1; index > 0; index -= 1) {
        const x = column * index
        parts.push(
          `L${x + curve},${y(index)}`,
          `C${x},${y(index)} ${x},${y(index - 1)} ${x - curve},${y(index - 1)}`
        )
      }
      parts.push(`L0,${y(0)}`)
    } else {
      for (let index = 1; index < counts.length; index += 1) {
        const x = column * index
        parts.push(
          `L${x - curve},${y(index - 1)}`,
          `C${x},${y(index - 1)} ${x},${y(index)} ${x + curve},${y(index)}`
        )
      }
      parts.push(`L${BAND_WIDTH},${y(counts.length - 1)}`)
    }
    return parts.join(" ")
  }
  const start = (middle - halves[0]).toFixed(2)
  const end = (middle + halves[counts.length - 1]).toFixed(2)
  return `M0,${start} ${edge(-1, false)} L${BAND_WIDTH},${end} ${edge(1, true)} Z`
}

/**
 * The triage funnel under the widgets: one band that narrows from cases
 * created through triaged, verdict set by agent and auto-closed to verdict
 * upheld, with the change at each stage.
 */
export function EvalFunnel({ funnel }: { funnel: TriageFunnelRead }) {
  const stages = funnelStages(funnel)
  return (
    <section
      aria-label="Triage funnel"
      className="shrink-0 border-b pb-3 pl-[18px] pr-4 pt-3"
    >
      <div className="flex items-center gap-1.5">
        <h2 className="text-xs text-muted-foreground">Triage funnel</h2>
        <Definition title="Triage funnel" text={EVAL_DEFINITIONS.funnel} />
      </div>
      {funnel.cases === 0 ? (
        <div className="flex flex-col gap-1 pt-2">
          <span className="text-sm text-muted-foreground">No data yet</span>
          <span className="text-xs text-muted-foreground/70">
            No cases were created in this range.
          </span>
        </div>
      ) : (
        <div className="relative mt-2">
          <svg
            aria-hidden
            viewBox={`0 0 ${BAND_WIDTH} ${BAND_HEIGHT}`}
            preserveAspectRatio="none"
            className="pointer-events-none absolute inset-x-0 top-[46px] h-[92px] w-full"
          >
            <path
              d={funnelBandPath(stages.map((stage) => stage.count))}
              fill="hsl(var(--primary) / 0.3)"
              stroke="hsl(var(--primary))"
              strokeWidth={1.25}
              vectorEffect="non-scaling-stroke"
            />
          </svg>
          <ol className="relative grid h-[168px] grid-cols-5">
            {stages.map((stage, index) => {
              const before = stages[index - 1]
              return (
                <li
                  key={stage.stage}
                  className="flex min-w-0 flex-col justify-between border-l border-foreground/25 pl-3 pr-2 first:border-l-0 first:pl-0"
                >
                  <span className="flex flex-col">
                    <span className="text-lg font-medium leading-tight tabular-nums">
                      {stage.count.toLocaleString()}
                    </span>
                    <span className="truncate text-xs text-muted-foreground">
                      {stage.stage}
                    </span>
                  </span>
                  <span className="h-4 text-xs tabular-nums text-muted-foreground">
                    {before ? stageDrop(stage.count, before.count) : null}
                  </span>
                </li>
              )
            })}
          </ol>
        </div>
      )}
    </section>
  )
}
