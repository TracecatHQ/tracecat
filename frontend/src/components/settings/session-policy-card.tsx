"use client"

import { SettingsRow } from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useSessionPolicy } from "@/hooks/use-session-policy"

const HOUR_SECONDS = 3600
const DAY_SECONDS = 24 * HOUR_SECONDS
const DEFAULT_VALUE = "default"
const PRESET_SECONDS = [
  HOUR_SECONDS,
  4 * HOUR_SECONDS,
  8 * HOUR_SECONDS,
  12 * HOUR_SECONDS,
  DAY_SECONDS,
  3 * DAY_SECONDS,
  7 * DAY_SECONDS,
  14 * DAY_SECONDS,
  30 * DAY_SECONDS,
]

function plural(count: number, unit: string): string {
  return `${count} ${unit}${count === 1 ? "" : "s"}`
}

/** Format a session length such as `8 hours` or `7 days`. */
export function formatSessionLength(seconds: number): string {
  if (seconds % DAY_SECONDS === 0) {
    return plural(seconds / DAY_SECONDS, "day")
  }
  if (seconds % HOUR_SECONDS === 0) {
    return plural(seconds / HOUR_SECONDS, "hour")
  }
  if (seconds % 60 === 0) {
    return plural(seconds / 60, "minute")
  }
  return plural(seconds, "second")
}

/** Organization setting row: how long members stay signed in. */
export function SessionPolicyCard() {
  const { policy, isLoading, updatePolicy, isPending } = useSessionPolicy()
  const id = "session-max-age"
  const platformMaxAge = policy?.platform_max_age_seconds
  const current = policy?.session_max_age_seconds ?? null
  const options = new Set(
    PRESET_SECONDS.filter(
      (seconds) => platformMaxAge !== undefined && seconds < platformMaxAge
    )
  )
  if (current !== null) {
    options.add(current)
  }
  const sortedOptions = [...options].sort((a, b) => a - b)
  return (
    <SettingsRow
      label={<Label htmlFor={id}>Maximum session length</Label>}
      description="Sign members out this long after they sign in. Members of several organizations get the shortest limit."
    >
      <Select
        value={current === null ? DEFAULT_VALUE : String(current)}
        disabled={isLoading || isPending || !policy}
        onValueChange={(value) => {
          const next = value === DEFAULT_VALUE ? null : Number(value)
          if (next !== current) {
            void updatePolicy(next).catch(() => undefined)
          }
        }}
      >
        <SelectTrigger id={id} className="w-40">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={DEFAULT_VALUE}>
            {platformMaxAge === undefined
              ? "Default"
              : `Default (${formatSessionLength(platformMaxAge)})`}
          </SelectItem>
          {sortedOptions.map((seconds) => (
            <SelectItem key={seconds} value={String(seconds)}>
              {formatSessionLength(seconds)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </SettingsRow>
  )
}
