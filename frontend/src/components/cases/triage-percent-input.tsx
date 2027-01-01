"use client"

import { AutoSaveInput } from "@/components/settings/auto-save-input"
import { BPS_SCALE, bpsToPercent, percentToBps } from "@/lib/triage"

/** Props for {@link TriagePercentInput}. */
export interface TriagePercentInputProps {
  label: string
  bps: number
  /** Lowest value allowed, in basis points. */
  minBps?: number
  disabled?: boolean
  onSave: (bps: number) => Promise<void>
}

/** A percent input that saves basis points on Enter or blur. */
export function TriagePercentInput({
  label,
  bps,
  minBps = 0,
  disabled,
  onSave,
}: TriagePercentInputProps) {
  return (
    <div className="flex items-center gap-1.5">
      <AutoSaveInput
        aria-label={label}
        inputMode="decimal"
        className="h-8 w-20 text-right tabular-nums"
        value={String(bpsToPercent(bps))}
        disabled={disabled}
        validate={(value) => {
          const next = percentToBps(value)
          return next === null || next < minBps
            ? `Enter a number from ${bpsToPercent(minBps)} to ${bpsToPercent(BPS_SCALE)}.`
            : undefined
        }}
        normalize={(value) => value.trim().replace(/%$/, "").trim()}
        onSave={async (value) => {
          const next = percentToBps(value)
          if (next === null) {
            throw new Error("Invalid percent")
          }
          await onSave(next)
          return String(bpsToPercent(next))
        }}
      />
      <span className="text-xs text-muted-foreground">%</span>
    </div>
  )
}
