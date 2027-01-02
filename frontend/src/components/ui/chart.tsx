"use client"

import * as React from "react"
import * as RechartsPrimitive from "recharts"
import type {
  NameType,
  ValueType,
} from "recharts/types/component/DefaultTooltipContent"
import { cn } from "@/lib/utils"

/** Label and CSS color of each series of a chart, keyed by its data key. */
export type ChartConfig = Record<
  string,
  { label?: React.ReactNode; color?: string }
>

const ChartContext = React.createContext<{ config: ChartConfig } | null>(null)

function useChart() {
  const context = React.useContext(ChartContext)
  if (!context) {
    throw new Error("useChart must be used within a <ChartContainer />")
  }
  return context
}

/**
 * The shadcn chart container: sizes a Recharts chart to its parent, themes
 * its parts and exposes each series color as `--color-<key>`.
 */
const ChartContainer = React.forwardRef<
  HTMLDivElement,
  React.ComponentProps<"div"> & {
    config: ChartConfig
    children: React.ComponentProps<
      typeof RechartsPrimitive.ResponsiveContainer
    >["children"]
  }
>(({ id, className, children, config, ...props }, ref) => {
  const uniqueId = React.useId()
  const chartId = `chart-${id ?? uniqueId.replace(/:/g, "")}`
  return (
    <ChartContext.Provider value={{ config }}>
      <div
        data-chart={chartId}
        ref={ref}
        className={cn(
          "flex aspect-video justify-center text-xs [&_.recharts-cartesian-axis-tick_text]:fill-muted-foreground [&_.recharts-cartesian-grid_line[stroke='#ccc']]:stroke-border/50 [&_.recharts-curve.recharts-tooltip-cursor]:stroke-border [&_.recharts-layer]:outline-none [&_.recharts-rectangle.recharts-tooltip-cursor]:fill-muted [&_.recharts-reference-line_[stroke='#ccc']]:stroke-border [&_.recharts-sector]:outline-none [&_.recharts-surface]:outline-none",
          className
        )}
        {...props}
      >
        <ChartStyle id={chartId} config={config} />
        <RechartsPrimitive.ResponsiveContainer>
          {children}
        </RechartsPrimitive.ResponsiveContainer>
      </div>
    </ChartContext.Provider>
  )
})
ChartContainer.displayName = "ChartContainer"

function ChartStyle({ id, config }: { id: string; config: ChartConfig }) {
  const declarations = Object.entries(config)
    .filter(([, item]) => item.color)
    .map(([key, item]) => `  --color-${key}: ${item.color};`)
  if (declarations.length === 0) {
    return null
  }
  return <style>{`[data-chart=${id}] {\n${declarations.join("\n")}\n}`}</style>
}

const ChartTooltip = RechartsPrimitive.Tooltip

/** Props for {@link ChartTooltipContent}. */
export interface ChartTooltipContentProps
  extends RechartsPrimitive.TooltipProps<ValueType, NameType> {
  className?: string
  hideLabel?: boolean
  /** Formats one series value; defaults to the locale number format. */
  valueFormatter?: (value: ValueType, key: string) => React.ReactNode
}

/** The shadcn tooltip body: the axis label, then a swatch, name and value per series. */
function ChartTooltipContent({
  active,
  payload,
  label,
  labelFormatter,
  className,
  hideLabel = false,
  valueFormatter,
}: ChartTooltipContentProps) {
  const { config } = useChart()
  if (!active || !payload?.length) {
    return null
  }
  return (
    <div
      className={cn(
        "grid min-w-[8rem] items-start gap-1.5 rounded-lg border bg-background px-2.5 py-1.5 text-xs",
        className
      )}
    >
      {hideLabel ? null : (
        <div className="font-medium">
          {labelFormatter ? labelFormatter(label, payload) : label}
        </div>
      )}
      <div className="grid gap-1.5">
        {payload.map((item) => {
          const key = `${item.dataKey ?? item.name ?? "value"}`
          const value = item.value
          return (
            <div key={key} className="flex w-full items-center gap-2">
              <div
                className="size-2.5 shrink-0 rounded-[2px]"
                style={{ backgroundColor: `var(--color-${key})` }}
              />
              <span className="text-muted-foreground">
                {config[key]?.label ?? item.name}
              </span>
              {value === undefined || value === null ? null : (
                <span className="ml-auto pl-2 font-mono font-medium tabular-nums text-foreground">
                  {valueFormatter
                    ? valueFormatter(value, key)
                    : value.toLocaleString()}
                </span>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

export { ChartContainer, ChartStyle, ChartTooltip, ChartTooltipContent }
