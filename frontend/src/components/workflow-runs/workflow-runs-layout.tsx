"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import { format, sub } from "date-fns"
import {
  CalendarClockIcon,
  CalendarIcon,
  Check,
  CheckCircleIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  CirclePauseIcon,
  ClipboardListIcon,
  Clock3Icon,
  FlagTriangleRightIcon,
  ListVideoIcon,
  SignalIcon,
  TrafficConeIcon,
  UserIcon,
  WebhookIcon,
} from "lucide-react"
import { type ComponentType, useEffect, useMemo, useState } from "react"
import type { DateRange } from "react-day-picker"
import type {
  RelativeTimeFilter,
  TriggerType,
  WorkflowExecutionReadMinimal,
  WorkflowExecutionRelationFilter,
  WorkflowRunReadMinimal,
  WorkflowRunViewQuery,
  WorkflowRunViewRead,
} from "@/client"
import {
  CaseAddFilterMenu,
  CaseCustomFilterChip,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { CaseViewHeaderPortal } from "@/components/cases/case-view-header-slot"
import type { FilterMode } from "@/components/filters/filter-multi-select"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Calendar } from "@/components/ui/calendar"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import {
  type ListColumnOption,
  ListColumnPicker,
  type ListSortOption,
  ListSortSelect,
} from "@/components/views/list-controls"
import {
  ClearFiltersButton,
  SavedViewActions,
  SavedViewEditorPanel,
  SavedViewMenu,
  useSavedViewEditor,
} from "@/components/views/saved-view-switcher"
import {
  normalizeRunColumns,
  RUN_COLUMN_IDS,
  type RunColumnId,
} from "@/components/workflow-runs/workflow-run-item"
import { useLocalStorage } from "@/hooks/use-local-storage"
import {
  type ActiveSavedView,
  type SavedViewLists,
  type SavedViewPayload,
  useActiveSavedView,
  useSavedViewControls,
  useSavedViews,
} from "@/hooks/use-saved-views"
import {
  useWorkflowExecutionResetPoints,
  useWorkflowRunMutations,
  useWorkflowRuns,
} from "@/hooks/use-workflow-runs"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { getDisplayName } from "@/lib/auth"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

import { ResetWorkflowRunDialog } from "./reset-workflow-run-dialog"
import { WorkflowRunItem } from "./workflow-run-item"

type RunStatus = WorkflowExecutionReadMinimal["status"]
type GroupStatus = RunStatus | "UNKNOWN"

function _isRunStatus(status: GroupStatus): status is RunStatus {
  return status !== "UNKNOWN"
}

/** Fields the runs list can be sorted by, within the loaded page. */
type RunSortField = "start_time" | "close_time"

const DEFAULT_RUN_SORT: { field: RunSortField; direction: "asc" | "desc" } = {
  field: "start_time",
  direction: "desc",
}

const RELATION_OPTIONS: Array<{
  value: WorkflowExecutionRelationFilter
  label: string
}> = [
  { value: "all", label: "All" },
  { value: "root", label: "Root" },
  { value: "child", label: "Child" },
]
const RELATION_FILTER_OPTIONS = RELATION_OPTIONS.filter(
  (option) => option.value !== "all"
)
const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"
const LIMIT_OPTIONS = [50, 100, 250, 500]

const STATUS_FILTER_OPTIONS: Array<{
  value: RunStatus
  label: string
  icon: ComponentType<{ className?: string }>
  iconClassName: string
}> = [
  {
    value: "RUNNING",
    label: "Running",
    icon: FlagTriangleRightIcon,
    iconClassName: "text-blue-600",
  },
  {
    value: "FAILED",
    label: "Failed",
    icon: TrafficConeIcon,
    iconClassName: "text-red-600",
  },
  {
    value: "CANCELED",
    label: "Canceled",
    icon: CirclePauseIcon,
    iconClassName: "text-orange-600",
  },
  {
    value: "TERMINATED",
    label: "Terminated",
    icon: CirclePauseIcon,
    iconClassName: "text-red-600",
  },
  {
    value: "TIMED_OUT",
    label: "Timed out",
    icon: CirclePauseIcon,
    iconClassName: "text-amber-600",
  },
  {
    value: "COMPLETED",
    label: "Completed",
    icon: CheckCircleIcon,
    iconClassName: "text-green-600",
  },
  {
    value: "CONTINUED_AS_NEW",
    label: "Continued as new",
    icon: SignalIcon,
    iconClassName: "text-violet-600",
  },
]

const TRIGGER_FILTER_OPTIONS: Array<{
  value: TriggerType
  label: string
  icon: ComponentType<{ className?: string }>
  iconClassName: string
}> = [
  {
    value: "manual",
    label: "Manual",
    icon: FlagTriangleRightIcon,
    iconClassName: "text-blue-600",
  },
  {
    value: "scheduled",
    label: "Scheduled",
    icon: CalendarClockIcon,
    iconClassName: "text-green-600",
  },
  {
    value: "webhook",
    label: "Webhook",
    icon: WebhookIcon,
    iconClassName: "text-violet-600",
  },
  {
    value: "case",
    label: "Case",
    icon: SignalIcon,
    iconClassName: "text-orange-600",
  },
  {
    value: "form",
    label: "Form",
    icon: ClipboardListIcon,
    iconClassName: "text-sky-600",
  },
]

type TimeFilterOperator = "before" | "between" | "after"
type TimeFilterMode = "absolute" | "relative"
type RelativeTimeUnit = "minutes" | "hours" | "days" | "weeks" | "months"

interface TimeFilterState {
  operator: TimeFilterOperator
  mode: TimeFilterMode
  from: Date | null
  to: Date | null
  relativeValue: string
  relativeUnit: RelativeTimeUnit
}

function createDefaultTimeFilterState(): TimeFilterState {
  return {
    operator: "between",
    mode: "absolute",
    from: null,
    to: null,
    relativeValue: "",
    relativeUnit: "hours",
  }
}

const TIME_FILTER_OPERATOR_OPTIONS: Array<{
  value: TimeFilterOperator
  label: string
}> = [
  { value: "before", label: "Before" },
  { value: "between", label: "Between" },
  { value: "after", label: "After" },
]

const RELATIVE_TIME_UNIT_OPTIONS: RelativeTimeUnit[] = [
  "minutes",
  "hours",
  "days",
  "weeks",
  "months",
]

const RUN_SORT_OPTIONS: ListSortOption<RunSortField>[] = [
  {
    value: "start_time",
    label: "Start time",
    icon: <FlagTriangleRightIcon className="size-3.5" />,
  },
  {
    value: "close_time",
    label: "End time",
    icon: <CheckCircleIcon className="size-3.5" />,
  },
]

const RUN_COLUMN_OPTIONS: Array<ListColumnOption & { id: RunColumnId }> = [
  {
    id: "alias",
    label: "Alias",
    icon: <ClipboardListIcon className="size-3.5" />,
  },
  {
    id: "trigger",
    label: "Trigger",
    icon: <WebhookIcon className="size-3.5" />,
  },
  {
    id: "start_time",
    label: "Start time",
    icon: <FlagTriangleRightIcon className="size-3.5" />,
  },
  {
    id: "close_time",
    label: "End time",
    icon: <CheckCircleIcon className="size-3.5" />,
  },
  {
    id: "duration",
    label: "Duration",
    icon: <Clock3Icon className="size-3.5" />,
  },
]

const RELATIVE_PRESET_PATTERN =
  /^(before|after):(\d+)(minutes|hours|days|weeks|months)$/

/** Store a time filter in a view: relative windows as a preset, fixed bounds as dates. */
function timeFilterToView(value: TimeFilterState): RelativeTimeFilter | null {
  if (!isTimeFilterActive(value)) return null
  if (value.operator !== "between" && value.mode === "relative") {
    return {
      preset: `${value.operator}:${value.relativeValue}${value.relativeUnit}`,
    }
  }
  if (value.operator === "between") {
    const range = normalizeTimeFilterForQuery(value)
    return { start: range.from, end: range.to }
  }
  const anchor = value.from?.toISOString() ?? null
  return value.operator === "after" ? { start: anchor } : { end: anchor }
}

/** Rebuild a time filter from a view's stored window. */
function viewToTimeFilter(
  filter: RelativeTimeFilter | null | undefined
): TimeFilterState {
  const state = createDefaultTimeFilterState()
  const match = filter?.preset?.match(RELATIVE_PRESET_PATTERN)
  if (match) {
    return {
      ...state,
      operator: match[1] as TimeFilterOperator,
      mode: "relative",
      relativeValue: match[2],
      relativeUnit: match[3] as RelativeTimeUnit,
    }
  }
  if (filter?.start && filter.end) {
    return { ...state, from: new Date(filter.start), to: new Date(filter.end) }
  }
  if (filter?.start) {
    return { ...state, operator: "after", from: new Date(filter.start) }
  }
  if (filter?.end) {
    return { ...state, operator: "before", from: new Date(filter.end) }
  }
  return state
}

function cloneTimeFilterState(value: TimeFilterState): TimeFilterState {
  return {
    ...value,
    from: value.from ? new Date(value.from) : null,
    to: value.to ? new Date(value.to) : null,
  }
}

function formatTimeInputValue(value: Date | null): string {
  if (!value) {
    return ""
  }
  return format(value, "HH:mm:ss")
}

function applyTimeInput(value: Date | null, time: string): Date | null {
  if (!value) {
    return null
  }
  const [hoursText = "", minutesText = "", secondsText = "0"] = time.split(":")
  const hours = Number.parseInt(hoursText, 10)
  const minutes = Number.parseInt(minutesText, 10)
  const seconds = Number.parseInt(secondsText, 10)
  if (Number.isNaN(hours) || Number.isNaN(minutes) || Number.isNaN(seconds)) {
    return value
  }
  const next = new Date(value)
  next.setHours(hours, minutes, seconds, 0)
  return next
}

function applyDateInput(
  selectedDate: Date | null,
  currentValue: Date | null
): Date | null {
  if (!selectedDate) {
    return null
  }
  const next = new Date(selectedDate)
  if (currentValue) {
    next.setHours(
      currentValue.getHours(),
      currentValue.getMinutes(),
      currentValue.getSeconds(),
      currentValue.getMilliseconds()
    )
  }
  return next
}

function relativeDurationToDate(
  relativeValue: string,
  relativeUnit: RelativeTimeUnit
): Date | null {
  const amount = Number.parseInt(relativeValue, 10)
  if (!Number.isFinite(amount) || amount <= 0) {
    return null
  }

  switch (relativeUnit) {
    case "minutes":
      return sub(new Date(), { minutes: amount })
    case "hours":
      return sub(new Date(), { hours: amount })
    case "days":
      return sub(new Date(), { days: amount })
    case "weeks":
      return sub(new Date(), { weeks: amount })
    case "months":
      return sub(new Date(), { months: amount })
    default:
      return null
  }
}

function formatRelativeTimeLabel(
  relativeValue: string,
  relativeUnit: RelativeTimeUnit
): string | null {
  const amount = Number.parseInt(relativeValue, 10)
  if (!Number.isFinite(amount) || amount <= 0) {
    return null
  }
  const unit = amount === 1 ? relativeUnit.slice(0, -1) : relativeUnit
  return `${amount} ${unit} ago`
}

function formatRelativeUnitLabel(
  relativeUnit: RelativeTimeUnit,
  relativeValue?: string
): string {
  const amount = Number.parseInt(relativeValue ?? "", 10)
  const unit =
    Number.isFinite(amount) && amount === 1
      ? relativeUnit.slice(0, -1)
      : relativeUnit
  return `${unit} ago`
}

function normalizeTimeFilterForQuery(value: TimeFilterState): {
  from: string | null
  to: string | null
} {
  if (value.operator === "between") {
    if (!value.from || !value.to) {
      return { from: null, to: null }
    }
    const start = value.from
    const end = value.to
    const [normalizedFrom, normalizedTo] =
      start.getTime() <= end.getTime() ? [start, end] : [end, start]
    return {
      from: normalizedFrom.toISOString(),
      to: normalizedTo.toISOString(),
    }
  }

  const anchorDate =
    value.mode === "relative"
      ? relativeDurationToDate(value.relativeValue, value.relativeUnit)
      : value.from
  if (!anchorDate) {
    return { from: null, to: null }
  }

  if (value.operator === "after") {
    return { from: anchorDate.toISOString(), to: null }
  }

  return {
    from: null,
    to: anchorDate.toISOString(),
  }
}

function isTimeFilterActive(value: TimeFilterState): boolean {
  const normalized = normalizeTimeFilterForQuery(value)
  return normalized.from !== null || normalized.to !== null
}

function formatTimeFilterLabel(value: TimeFilterState): string | null {
  if (value.operator === "between") {
    if (!value.from || !value.to) {
      return null
    }
    const toDate = value.to
    const [normalizedFrom, normalizedTo] =
      value.from.getTime() <= toDate.getTime()
        ? [value.from, toDate]
        : [toDate, value.from]
    return `${format(normalizedFrom, "MMM d, HH:mm")} - ${format(
      normalizedTo,
      "MMM d, HH:mm"
    )}`
  }

  const prefix = value.operator === "after" ? "After " : "Before "

  if (value.mode === "relative") {
    const label = formatRelativeTimeLabel(
      value.relativeValue,
      value.relativeUnit
    )
    return label ? `${prefix}${label}` : null
  }

  if (!value.from) {
    return null
  }
  return `${prefix}${format(value.from, "MMM d, HH:mm")}`
}

function getTimeFilterValidationMessage(value: TimeFilterState): string | null {
  if (value.operator === "between") {
    if (!value.from || !value.to) {
      return "Select a start and end time."
    }
    if (value.to.getTime() < value.from.getTime()) {
      return "End time must be after start time."
    }
    return null
  }

  if (value.mode === "relative") {
    if (
      relativeDurationToDate(value.relativeValue, value.relativeUnit) === null
    ) {
      return "Enter a positive relative duration."
    }
    return null
  }

  if (!value.from) {
    return "Select a time."
  }
  return null
}

interface TimeFilterDateTimeFieldProps {
  label: string
  value: Date | null
  onDateChange: (value: Date | null) => void
  onTimeChange: (time: string) => void
}

interface TimeInputFieldProps {
  label: string
  value: Date | null
  disabled: boolean
  onChange: (time: string) => void
}

function TimeInputField({
  label,
  value,
  disabled,
  onChange,
}: TimeInputFieldProps) {
  return (
    <div className="space-y-1.5">
      <p className="text-[11px] font-medium text-muted-foreground">{label}</p>
      <div className="relative">
        <Input
          type="time"
          step={1}
          value={formatTimeInputValue(value)}
          onChange={(event) => onChange(event.target.value)}
          disabled={disabled}
          className="h-8 pr-8 text-xs appearance-none [&::-webkit-calendar-picker-indicator]:hidden [&::-webkit-calendar-picker-indicator]:appearance-none"
        />
        <Clock3Icon className="pointer-events-none absolute right-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
      </div>
    </div>
  )
}

function TimeFilterDateTimeField({
  label,
  value,
  onDateChange,
  onTimeChange,
}: TimeFilterDateTimeFieldProps) {
  const normalizedTimeLabel = /time/i.test(label) ? label : `${label} time`

  return (
    <div className="space-y-2">
      <p className="text-xs font-medium">{label}</p>
      <div className="overflow-hidden rounded-md">
        <Calendar
          mode="single"
          selected={value ?? undefined}
          onSelect={(date) => onDateChange(date ?? null)}
          className="p-2"
        />
        <div className="bg-card p-2">
          <TimeInputField
            label={normalizedTimeLabel}
            value={value}
            disabled={!value}
            onChange={onTimeChange}
          />
        </div>
      </div>
    </div>
  )
}

interface TimeFilterDateRangeFieldProps {
  from: Date | null
  to: Date | null
  onRangeChange: (range: DateRange | undefined) => void
  onFromTimeChange: (time: string) => void
  onToTimeChange: (time: string) => void
}

function TimeFilterDateRangeField({
  from,
  to,
  onRangeChange,
  onFromTimeChange,
  onToTimeChange,
}: TimeFilterDateRangeFieldProps) {
  const selectedRange = useMemo(
    () =>
      from
        ? {
            from,
            to: to ?? undefined,
          }
        : undefined,
    [from, to]
  )

  return (
    <div className="space-y-2">
      <p className="text-xs font-medium">Date range</p>
      <div className="overflow-hidden rounded-md">
        <Calendar
          mode="range"
          selected={selectedRange}
          onSelect={onRangeChange}
          numberOfMonths={2}
          className="p-2"
        />
        <div className="grid grid-cols-2 gap-2 bg-card p-2">
          <TimeInputField
            label="Start time"
            value={from}
            disabled={!from}
            onChange={onFromTimeChange}
          />
          <TimeInputField
            label="End time"
            value={to}
            disabled={!to}
            onChange={onToTimeChange}
          />
        </div>
      </div>
    </div>
  )
}

interface TimeFilterFormProps {
  value: TimeFilterState
  onChange: (value: TimeFilterState) => void
  onDone: () => void
}

/** The editor for a run time filter; it applies on Apply, not on each edit. */
function TimeFilterForm({ value, onChange, onDone }: TimeFilterFormProps) {
  const [draft, setDraft] = useState<TimeFilterState>(() =>
    cloneTimeFilterState(value)
  )
  const [attemptedApply, setAttemptedApply] = useState(false)

  const validationMessage = getTimeFilterValidationMessage(draft)
  const visibleValidationMessage =
    attemptedApply && validationMessage ? validationMessage : null
  const relativeUnitLabel = formatRelativeUnitLabel(
    draft.relativeUnit,
    draft.relativeValue
  )

  const handleApply = () => {
    if (validationMessage) {
      setAttemptedApply(true)
      return
    }
    onChange(cloneTimeFilterState(draft))
    onDone()
  }

  const handleClear = () => {
    const cleared = createDefaultTimeFilterState()
    onChange(cleared)
    onDone()
  }

  return (
    <div className="p-3">
      <div className="space-y-3">
        <div className="space-y-1">
          <p className="text-[11px] font-medium text-muted-foreground">
            Condition
          </p>
          <div className="inline-flex w-full rounded-md border border-input p-0.5">
            {TIME_FILTER_OPERATOR_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                className={cn(
                  "flex-1 rounded px-2 py-1 text-xs transition-colors",
                  draft.operator === option.value
                    ? "bg-muted text-foreground"
                    : "text-muted-foreground hover:text-foreground"
                )}
                onClick={() =>
                  setDraft((previous) => ({
                    ...previous,
                    operator: option.value,
                  }))
                }
              >
                {option.label}
              </button>
            ))}
          </div>
        </div>

        {draft.operator === "between" ? (
          <TimeFilterDateRangeField
            from={draft.from}
            to={draft.to}
            onRangeChange={(range) =>
              setDraft((previous) => ({
                ...previous,
                from: range?.from
                  ? applyDateInput(range.from, previous.from)
                  : null,
                to: range?.to ? applyDateInput(range.to, previous.to) : null,
              }))
            }
            onFromTimeChange={(time) =>
              setDraft((previous) => ({
                ...previous,
                from: applyTimeInput(previous.from, time),
              }))
            }
            onToTimeChange={(time) =>
              setDraft((previous) => ({
                ...previous,
                to: applyTimeInput(previous.to, time),
              }))
            }
          />
        ) : (
          <>
            <div className="space-y-1">
              <p className="text-[11px] font-medium text-muted-foreground">
                Mode
              </p>
              <div className="inline-flex w-full rounded-md border border-input p-0.5">
                {(["relative", "absolute"] as TimeFilterMode[]).map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    className={cn(
                      "flex-1 rounded px-2 py-1 text-xs capitalize transition-colors",
                      draft.mode === mode
                        ? "bg-muted text-foreground"
                        : "text-muted-foreground hover:text-foreground"
                    )}
                    onClick={() =>
                      setDraft((previous) => ({
                        ...previous,
                        mode,
                      }))
                    }
                  >
                    {mode}
                  </button>
                ))}
              </div>
            </div>

            {draft.mode === "relative" ? (
              <div className="space-y-2">
                <p className="text-xs font-medium">Relative time</p>
                <div className="flex items-center gap-2">
                  <Input
                    type="number"
                    min={1}
                    value={draft.relativeValue}
                    placeholder="e.g. 24"
                    onChange={(event) =>
                      setDraft((previous) => ({
                        ...previous,
                        relativeValue: event.target.value,
                      }))
                    }
                    className="h-8 text-xs"
                  />
                  <Select
                    value={draft.relativeUnit}
                    onValueChange={(nextValue) =>
                      setDraft((previous) => ({
                        ...previous,
                        relativeUnit: nextValue as RelativeTimeUnit,
                      }))
                    }
                  >
                    <SelectTrigger className="h-8 w-[130px] text-xs">
                      <SelectValue>{relativeUnitLabel}</SelectValue>
                    </SelectTrigger>
                    <SelectContent align="start">
                      {RELATIVE_TIME_UNIT_OPTIONS.map((unit) => (
                        <SelectItem key={unit} value={unit}>
                          {formatRelativeUnitLabel(unit)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>
            ) : (
              <TimeFilterDateTimeField
                label="Time"
                value={draft.from}
                onDateChange={(date) =>
                  setDraft((previous) => ({
                    ...previous,
                    from: applyDateInput(date, previous.from),
                  }))
                }
                onTimeChange={(time) =>
                  setDraft((previous) => ({
                    ...previous,
                    from: applyTimeInput(previous.from, time),
                  }))
                }
              />
            )}
          </>
        )}

        {visibleValidationMessage ? (
          <p className="text-[11px] text-destructive">
            {visibleValidationMessage}
          </p>
        ) : null}

        <div className="flex items-center justify-end gap-2 pt-1">
          <Button
            variant="ghost"
            size="sm"
            className="h-7 gap-1 px-2 text-xs"
            onClick={handleClear}
          >
            Reset
            <Cross2Icon className="size-3" />
          </Button>
          <Button size="sm" className="h-7 px-2 text-xs" onClick={handleApply}>
            Apply
          </Button>
        </div>
      </div>
    </div>
  )
}

/**
 * Renders a filter *threshold*, not an elapsed duration.
 *
 * Deliberately not `formatDurationCompact` from `@/lib/time`: this caps at hours
 * on purpose, because a threshold reads better as ">= 48h" than ">= 2d". The two
 * agree below 24h, so consolidating them looks safe and silently rewrites every
 * label above it.
 */
function formatDurationValue(seconds: number): string {
  if (seconds < 60) {
    return `${seconds}s`
  }
  if (seconds < 3600) {
    return `${Math.floor(seconds / 60)}m`
  }
  return `${Math.floor(seconds / 3600)}h`
}

function formatDurationRangeLabel(
  minSeconds: number | null,
  maxSeconds: number | null
): string | null {
  if (minSeconds === null && maxSeconds === null) {
    return null
  }
  if (minSeconds !== null && maxSeconds !== null) {
    return `${formatDurationValue(minSeconds)} - ${formatDurationValue(maxSeconds)}`
  }
  if (minSeconds !== null) {
    return `>= ${formatDurationValue(minSeconds)}`
  }
  return `<= ${formatDurationValue(maxSeconds ?? 0)}`
}

interface DurationFilterFormProps {
  minSeconds: number | null
  maxSeconds: number | null
  onChange: (next: {
    minSeconds: number | null
    maxSeconds: number | null
  }) => void
}

/** The editor for the run duration filter. */
function DurationFilterForm({
  minSeconds,
  maxSeconds,
  onChange,
}: DurationFilterFormProps) {
  return (
    <div className="w-[280px] p-3">
      <div className="space-y-3">
        <div className="space-y-1">
          <p className="text-xs font-medium">Minimum (seconds)</p>
          <Input
            type="number"
            min={0}
            value={minSeconds ?? ""}
            onChange={(event) => {
              const value = event.target.value
              if (value === "") {
                onChange({ minSeconds: null, maxSeconds })
                return
              }
              const parsed = Number.parseInt(value, 10)
              onChange({
                minSeconds: Number.isNaN(parsed) ? null : Math.max(parsed, 0),
                maxSeconds,
              })
            }}
            className="h-8 text-xs"
          />
        </div>
        <div className="space-y-1">
          <p className="text-xs font-medium">Maximum (seconds)</p>
          <Input
            type="number"
            min={0}
            value={maxSeconds ?? ""}
            onChange={(event) => {
              const value = event.target.value
              if (value === "") {
                onChange({ minSeconds, maxSeconds: null })
                return
              }
              const parsed = Number.parseInt(value, 10)
              onChange({
                minSeconds,
                maxSeconds: Number.isNaN(parsed) ? null : Math.max(parsed, 0),
              })
            }}
            className="h-8 text-xs"
          />
        </div>
        <Button
          variant="ghost"
          size="sm"
          className="h-7 gap-1 px-2 text-xs"
          onClick={() => onChange({ minSeconds: null, maxSeconds: null })}
        >
          Reset
          <Cross2Icon className="size-3" />
        </Button>
      </div>
    </div>
  )
}

/**
 * The runs page: resolves the view named in the URL, then shows the list.
 *
 * With `fromCaseTask`, it lists only the runs started from case tasks
 * (response action runs), without saved views.
 */
export function WorkflowRunsLayout({
  fromCaseTask = false,
}: {
  fromCaseTask?: boolean
}) {
  const workspaceId = useWorkspaceId()
  const lists = useSavedViews<WorkflowRunViewRead>("runs", workspaceId)
  const active = useActiveSavedView(lists)
  // Wait for the view named in the URL, so the list never flashes unfiltered.
  if (active.isLoading && !fromCaseTask) {
    return null
  }
  // Mount the list once per view, with the view's filters as its start state.
  return (
    <WorkflowRunsList
      key={active.view?.id ?? "all"}
      lists={lists}
      active={active}
      fromCaseTask={fromCaseTask}
    />
  )
}

function WorkflowRunsList({
  lists,
  active,
  fromCaseTask,
}: {
  lists: SavedViewLists<WorkflowRunViewRead>
  active: ActiveSavedView<WorkflowRunViewRead>
  fromCaseTask: boolean
}) {
  const { view } = active
  const viewQuery = view?.query
  const workspaceId = useWorkspaceId()
  const { members } = useWorkspaceMembers(workspaceId)
  const [limit, setLimit] = useState(50)
  const [searchTerm, setSearchTerm] = useState(viewQuery?.search ?? "")
  const [relation, setRelation] = useState<WorkflowExecutionRelationFilter>(
    viewQuery?.relation ?? "all"
  )
  const [statusFilter, setStatusFilter] = useState<RunStatus[]>(
    viewQuery?.status ?? []
  )
  const [statusMode, setStatusMode] = useState<FilterMode>(
    viewQuery?.status_mode ?? "include"
  )
  const [triggerFilter, setTriggerFilter] = useState<TriggerType[]>(
    viewQuery?.trigger ?? []
  )
  const [userFilter, setUserFilter] = useState<string[]>(
    viewQuery?.user_id ? [viewQuery.user_id] : []
  )
  const [startTimeFilter, setStartTimeFilter] = useState<TimeFilterState>(() =>
    viewToTimeFilter(viewQuery?.start_time)
  )
  const [closeTimeFilter, setCloseTimeFilter] = useState<TimeFilterState>(() =>
    viewToTimeFilter(viewQuery?.close_time)
  )
  const [durationMinSeconds, setDurationMinSeconds] = useState<number | null>(
    viewQuery?.duration_gte_seconds ?? null
  )
  const [durationMaxSeconds, setDurationMaxSeconds] = useState<number | null>(
    viewQuery?.duration_lte_seconds ?? null
  )
  const [selectedExecutionIds, setSelectedExecutionIds] = useState<Set<string>>(
    new Set()
  )
  const [sortField, setSortField] = useState<RunSortField>(
    view?.order_by ?? DEFAULT_RUN_SORT.field
  )
  const [sortDirection, setSortDirection] = useState<"asc" | "desc">(
    view?.sort ?? DEFAULT_RUN_SORT.direction
  )
  // A view keeps its own columns; without one, the choice is the user's own.
  const [personalColumns, setPersonalColumns] = useLocalStorage<string[]>(
    "runs-columns",
    [...RUN_COLUMN_IDS]
  )
  const [viewColumns, setViewColumns] = useState<RunColumnId[] | null>(
    view?.columns ? normalizeRunColumns(view.columns) : null
  )
  const columns = viewColumns ?? normalizeRunColumns(personalColumns)
  const toggleColumn = (column: RunColumnId) => {
    const next = columns.includes(column)
      ? columns.filter((id) => id !== column)
      : normalizeRunColumns([...columns, column])
    if (view) {
      setViewColumns(next)
    } else {
      setPersonalColumns(next)
    }
  }
  const [resetDialogOpen, setResetDialogOpen] = useState(false)
  const [bulkCancelConfirmOpen, setBulkCancelConfirmOpen] = useState(false)
  const [bulkTerminateConfirmOpen, setBulkTerminateConfirmOpen] =
    useState(false)
  const [resetTargetExecutionIds, setResetTargetExecutionIds] = useState<
    string[]
  >([])
  // Relative windows resolve against now: pin them per selection, or the
  // query changes on every render and pagination resets.
  const startRange = useMemo(
    () => normalizeTimeFilterForQuery(startTimeFilter),
    [startTimeFilter]
  )
  const closeRange = useMemo(
    () => normalizeTimeFilterForQuery(closeTimeFilter),
    [closeTimeFilter]
  )

  const {
    runs,
    hasNextPage,
    hasPreviousPage,
    goToNextPage,
    goToPreviousPage,
    currentPage,
    startItem,
    endItem,
    isLoading,
    error,
  } = useWorkflowRuns(
    {
      searchTerm,
      relation,
      status: statusFilter,
      statusMode,
      trigger: triggerFilter,
      userId: userFilter[0] === "me" ? "current" : (userFilter[0] ?? undefined),
      startTimeFrom: startRange.from,
      startTimeTo: startRange.to,
      closeTimeFrom: closeRange.from,
      closeTimeTo: closeRange.to,
      durationGteSeconds: durationMinSeconds,
      durationLteSeconds: durationMaxSeconds,
      fromCaseTask,
    },
    {
      limit,
    }
  )

  const {
    cancelRun,
    terminateRun,
    bulkCancelRuns,
    bulkTerminateRuns,
    resetRun,
    bulkResetRuns,
    isCanceling,
    isTerminating,
    isBulkCanceling,
    isBulkTerminating,
    isResetting,
    isBulkResetting,
  } = useWorkflowRunMutations()
  const singleResetExecutionId =
    resetTargetExecutionIds.length === 1 ? resetTargetExecutionIds[0] : null
  const { data: resetPoints, isLoading: resetPointsLoading } =
    useWorkflowExecutionResetPoints(singleResetExecutionId, {
      enabled: resetDialogOpen && singleResetExecutionId !== null,
    })

  // Temporal cannot order its results, so the sort applies to the loaded
  // page only.
  const sortedRuns = useMemo(() => {
    const direction = sortDirection === "asc" ? 1 : -1
    function timeOf(run: WorkflowRunReadMinimal): number | null {
      const value = sortField === "start_time" ? run.start_time : run.close_time
      return value ? new Date(value).getTime() : null
    }
    return [...runs].sort((a, b) => {
      const left = timeOf(a)
      const right = timeOf(b)
      // Runs still open have no end time; keep them first.
      if (left === null || right === null) {
        if (left === right) return 0
        return left === null ? -1 : 1
      }
      return (left - right) * direction
    })
  }, [runs, sortField, sortDirection])
  const userFilterOptions = useMemo(
    () =>
      (members ?? []).map((member) => ({
        value: member.user_id,
        label: getDisplayName({
          first_name: member.first_name,
          last_name: member.last_name,
          email: member.email,
        }),
        icon: UserIcon,
        iconClassName: "text-muted-foreground",
      })),
    [members]
  )

  const hasFilters =
    searchTerm.trim().length > 0 ||
    relation !== "all" ||
    statusFilter.length > 0 ||
    statusMode !== "include" ||
    triggerFilter.length > 0 ||
    userFilter.length > 0 ||
    isTimeFilterActive(startTimeFilter) ||
    isTimeFilterActive(closeTimeFilter) ||
    durationMinSeconds !== null ||
    durationMaxSeconds !== null

  const selectedCount = selectedExecutionIds.size
  const selectedRunningExecutionIds = useMemo(
    () =>
      runs
        .filter(
          (run) => selectedExecutionIds.has(run.id) && run.status === "RUNNING"
        )
        .map((run) => run.id),
    [runs, selectedExecutionIds]
  )
  const selectedRunningCount = selectedRunningExecutionIds.length
  const allVisibleSelected =
    runs.length > 0 && runs.every((run) => selectedExecutionIds.has(run.id))
  const showingLabel = useMemo(() => {
    if (runs.length === 0 || startItem === 0 || endItem === 0) {
      return null
    }
    return `Showing ${startItem}-${endItem}`
  }, [endItem, runs.length, startItem])
  const showPaginationControls =
    runs.length > 0 || hasNextPage || hasPreviousPage

  useEffect(() => {
    setSelectedExecutionIds(new Set())
  }, [
    searchTerm,
    relation,
    statusFilter,
    statusMode,
    triggerFilter,
    userFilter,
    startTimeFilter,
    closeTimeFilter,
    durationMinSeconds,
    durationMaxSeconds,
    currentPage,
    limit,
  ])

  const handleSelectAllVisible = () => {
    if (allVisibleSelected) {
      setSelectedExecutionIds(new Set())
      return
    }
    setSelectedExecutionIds(new Set(runs.map((run) => run.id)))
  }

  const handleToggleRunSelection = (executionId: string, checked: boolean) => {
    setSelectedExecutionIds((previous) => {
      const next = new Set(previous)
      if (checked) {
        next.add(executionId)
      } else {
        next.delete(executionId)
      }
      return next
    })
  }

  const openSingleResetDialog = (executionId: string) => {
    setResetTargetExecutionIds([executionId])
    setResetDialogOpen(true)
  }

  const openBulkResetDialog = () => {
    if (selectedExecutionIds.size === 0) {
      return
    }
    setResetTargetExecutionIds(Array.from(selectedExecutionIds))
    setResetDialogOpen(true)
  }

  const handleCancelRun = async (executionId: string) => {
    try {
      await cancelRun(executionId)
    } catch (e) {
      toast({
        variant: "destructive",
        title: "Failed to cancel run",
        description: e instanceof Error ? e.message : "Unknown error",
      })
    }
  }

  const handleTerminateRun = async (executionId: string) => {
    try {
      await terminateRun({ executionId })
    } catch (e) {
      toast({
        variant: "destructive",
        title: "Failed to terminate run",
        description: e instanceof Error ? e.message : "Unknown error",
      })
    }
  }

  const handleResetSubmit = async (input: {
    eventId?: number | null
    reason?: string | null
    reapplyType: "all_eligible" | "signal_only" | "none"
  }) => {
    try {
      if (resetTargetExecutionIds.length === 1) {
        await resetRun({
          executionId: resetTargetExecutionIds[0],
          eventId: input.eventId,
          reason: input.reason,
          reapplyType: input.reapplyType,
        })
      } else {
        await bulkResetRuns({
          executionIds: resetTargetExecutionIds,
          eventId: input.eventId,
          reason: input.reason,
          reapplyType: input.reapplyType,
        })
      }
      setSelectedExecutionIds(new Set())
      setResetTargetExecutionIds([])
    } catch (e) {
      toast({
        variant: "destructive",
        title: "Failed to reset run",
        description: e instanceof Error ? e.message : "Unknown error",
      })
    }
  }

  const handleBulkCancelSelected = async () => {
    if (selectedRunningExecutionIds.length === 0) {
      setBulkCancelConfirmOpen(false)
      return
    }
    try {
      await bulkCancelRuns({ executionIds: selectedRunningExecutionIds })
      setSelectedExecutionIds(new Set())
    } catch (e) {
      toast({
        variant: "destructive",
        title: "Failed to cancel selected runs",
        description: e instanceof Error ? e.message : "Unknown error",
      })
    } finally {
      setBulkCancelConfirmOpen(false)
    }
  }

  const handleBulkTerminateSelected = async () => {
    if (selectedRunningExecutionIds.length === 0) {
      setBulkTerminateConfirmOpen(false)
      return
    }
    try {
      await bulkTerminateRuns({ executionIds: selectedRunningExecutionIds })
      setSelectedExecutionIds(new Set())
    } catch (e) {
      toast({
        variant: "destructive",
        title: "Failed to terminate selected runs",
        description: e instanceof Error ? e.message : "Unknown error",
      })
    } finally {
      setBulkTerminateConfirmOpen(false)
    }
  }

  const current = useMemo<SavedViewPayload<WorkflowRunViewQuery>>(
    () => ({
      query: {
        search: searchTerm.trim() || null,
        relation: relation === "all" ? null : relation,
        status: statusFilter.length > 0 ? statusFilter : null,
        status_mode: statusMode === "include" ? null : statusMode,
        trigger: triggerFilter.length > 0 ? triggerFilter : null,
        user_id: userFilter[0] ?? null,
        start_time: timeFilterToView(startTimeFilter),
        close_time: timeFilterToView(closeTimeFilter),
        duration_gte_seconds: durationMinSeconds,
        duration_lte_seconds: durationMaxSeconds,
      },
      order_by: sortField,
      sort: sortDirection,
      columns,
    }),
    [
      searchTerm,
      relation,
      statusFilter,
      statusMode,
      triggerFilter,
      userFilter,
      startTimeFilter,
      closeTimeFilter,
      durationMinSeconds,
      durationMaxSeconds,
      sortField,
      sortDirection,
      columns,
    ]
  )
  const saved = useMemo<SavedViewPayload<WorkflowRunViewQuery> | null>(
    () =>
      view
        ? {
            query: view.query,
            order_by: view.order_by ?? DEFAULT_RUN_SORT.field,
            sort: view.sort ?? DEFAULT_RUN_SORT.direction,
            columns: view.columns ? normalizeRunColumns(view.columns) : columns,
          }
        : null,
    [view, columns]
  )
  const applyQuery = (query: WorkflowRunViewQuery | undefined) => {
    setSearchTerm(query?.search ?? "")
    setRelation(query?.relation ?? "all")
    setStatusFilter(query?.status ?? [])
    setStatusMode(query?.status_mode ?? "include")
    setTriggerFilter(query?.trigger ?? [])
    setUserFilter(query?.user_id ? [query.user_id] : [])
    setStartTimeFilter(viewToTimeFilter(query?.start_time))
    setCloseTimeFilter(viewToTimeFilter(query?.close_time))
    setDurationMinSeconds(query?.duration_gte_seconds ?? null)
    setDurationMaxSeconds(query?.duration_lte_seconds ?? null)
  }
  const controls = useSavedViewControls<
    WorkflowRunViewQuery,
    WorkflowRunViewRead
  >({
    resource: "runs",
    workspaceId,
    lists,
    active,
    current,
    saved,
    onReset: () => {
      applyQuery(view?.query)
      setSortField(view?.order_by ?? DEFAULT_RUN_SORT.field)
      setSortDirection(view?.sort ?? DEFAULT_RUN_SORT.direction)
      setViewColumns(view?.columns ? normalizeRunColumns(view.columns) : null)
    },
  })
  const editor = useSavedViewEditor()

  const resetFilters = () => {
    setSearchTerm("")
    setRelation("all")
    setStatusFilter([])
    setStatusMode("include")
    setTriggerFilter([])
    setUserFilter([])
    setStartTimeFilter(createDefaultTimeFilterState())
    setCloseTimeFilter(createDefaultTimeFilterState())
    setDurationMinSeconds(null)
    setDurationMaxSeconds(null)
  }

  const isMutating =
    isCanceling ||
    isTerminating ||
    isBulkCanceling ||
    isBulkTerminating ||
    isResetting ||
    isBulkResetting

  if (error) {
    return <AlertNotification message={error.message} />
  }

  const startTimeLabel = formatTimeFilterLabel(startTimeFilter)
  const closeTimeLabel = formatTimeFilterLabel(closeTimeFilter)
  const durationLabel = formatDurationRangeLabel(
    durationMinSeconds,
    durationMaxSeconds
  )
  const hasFilterChips =
    relation !== "all" ||
    statusFilter.length > 0 ||
    triggerFilter.length > 0 ||
    userFilter.length > 0 ||
    startTimeLabel !== null ||
    closeTimeLabel !== null ||
    durationLabel !== null
  const noMode = () => {}

  function setStatuses(value: string[]) {
    setStatusFilter(value as RunStatus[])
    // An emptied filter starts over as "is", not the last operator used.
    if (value.length === 0) {
      setStatusMode("include")
    }
  }

  function setRelationFilter(value: string[]) {
    const next = value.at(-1)
    setRelation(next === "root" || next === "child" ? next : "all")
  }

  function setSingleUserFilter(value: string[]) {
    const next = value.at(-1)
    setUserFilter(next ? [next] : [])
  }

  function setDuration(next: {
    minSeconds: number | null
    maxSeconds: number | null
  }) {
    setDurationMinSeconds(next.minSeconds)
    setDurationMaxSeconds(next.maxSeconds)
  }

  const filterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "relation",
      label: "Relation",
      icon: <SignalIcon className={FILTER_ICON_CLASS} />,
      options: RELATION_FILTER_OPTIONS,
      value: relation === "all" ? [] : [relation],
      onChange: setRelationFilter,
    },
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <SignalIcon className={FILTER_ICON_CLASS} />,
      options: STATUS_FILTER_OPTIONS,
      value: statusFilter,
      onChange: setStatuses,
    },
    {
      kind: "multi",
      key: "trigger",
      label: "Trigger",
      icon: <WebhookIcon className={FILTER_ICON_CLASS} />,
      options: TRIGGER_FILTER_OPTIONS,
      value: triggerFilter,
      onChange: (value) => setTriggerFilter(value as TriggerType[]),
    },
    {
      kind: "multi",
      key: "user",
      label: "User",
      icon: <UserIcon className={FILTER_ICON_CLASS} />,
      options: userFilterOptions,
      value: userFilter,
      onChange: setSingleUserFilter,
    },
    {
      kind: "custom",
      key: "start_time",
      label: "Start time",
      icon: <CalendarIcon className={FILTER_ICON_CLASS} />,
      render: (onDone) => (
        <TimeFilterForm
          value={startTimeFilter}
          onChange={setStartTimeFilter}
          onDone={onDone}
        />
      ),
    },
    {
      kind: "custom",
      key: "end_time",
      label: "End time",
      icon: <CalendarIcon className={FILTER_ICON_CLASS} />,
      render: (onDone) => (
        <TimeFilterForm
          value={closeTimeFilter}
          onChange={setCloseTimeFilter}
          onDone={onDone}
        />
      ),
    },
    {
      kind: "custom",
      key: "duration",
      label: "Duration",
      icon: <Clock3Icon className={FILTER_ICON_CLASS} />,
      render: () => (
        <DurationFilterForm
          minSeconds={durationMinSeconds}
          maxSeconds={durationMaxSeconds}
          onChange={setDuration}
        />
      ),
    },
  ]

  return (
    <div className="flex size-full flex-col">
      <PageToolbar
        actions={
          <>
            {showPaginationControls && (
              <>
                <span className="text-xs text-muted-foreground">
                  {showingLabel ?? `${runs.length} runs`}
                </span>
                <button
                  type="button"
                  className={cn(
                    "inline-flex h-7 items-center gap-1 px-1 text-xs text-muted-foreground transition-colors",
                    hasPreviousPage
                      ? "hover:text-foreground"
                      : "cursor-not-allowed opacity-50"
                  )}
                  disabled={!hasPreviousPage || isLoading}
                  onClick={goToPreviousPage}
                  aria-label="Previous page"
                >
                  <ChevronLeftIcon className="mr-1 size-3.5" />
                  <span>Prev</span>
                </button>
                <button
                  type="button"
                  className={cn(
                    "inline-flex h-7 items-center gap-1 px-1 text-xs text-muted-foreground transition-colors",
                    hasNextPage
                      ? "hover:text-foreground"
                      : "cursor-not-allowed opacity-50"
                  )}
                  disabled={!hasNextPage || isLoading}
                  onClick={goToNextPage}
                  aria-label="Next page"
                >
                  <span>Next</span>
                  <ChevronRightIcon className="ml-1 size-3.5" />
                </button>
              </>
            )}
            <ListColumnPicker
              options={RUN_COLUMN_OPTIONS}
              visibleColumnIds={columns}
              onToggle={(id) => {
                const option = RUN_COLUMN_OPTIONS.find((item) => item.id === id)
                if (option) {
                  toggleColumn(option.id)
                }
              }}
            />
            <Select
              value={`${limit}`}
              onValueChange={(value) => setLimit(Number(value))}
              disabled={isLoading}
            >
              <SelectTrigger className="h-6 w-auto gap-1.5 rounded-md px-2 text-xs font-medium">
                <span className="text-muted-foreground">Limit</span>
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                {LIMIT_OPTIONS.map((option) => (
                  <SelectItem key={option} value={`${option}`}>
                    {option}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </>
        }
      >
        {!fromCaseTask && (
          <CaseViewHeaderPortal>
            <SavedViewMenu
              resource="runs"
              workspaceId={workspaceId}
              controls={controls}
              editor={editor}
            />
          </CaseViewHeaderPortal>
        )}
        <ListHeaderSearch
          aria-label={fromCaseTask ? "Search response runs" : "Search runs"}
          placeholder={
            fromCaseTask ? "Search response runs..." : "Search runs..."
          }
          value={searchTerm}
          onChange={(event) => setSearchTerm(event.target.value)}
        />
      </PageToolbar>

      {editor.mode && (
        <SavedViewEditorPanel
          key={
            editor.mode.kind === "create"
              ? "create"
              : `${editor.mode.kind}-${editor.mode.view.id}`
          }
          resource="runs"
          workspaceId={workspaceId}
          controls={controls}
          editor={editor}
          mode={editor.mode}
        />
      )}

      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          <>
            <Tooltip>
              <TooltipTrigger asChild>
                <div>
                  <ListSortSelect
                    options={RUN_SORT_OPTIONS}
                    field={sortField}
                    direction={sortDirection}
                    onChange={(field, direction) => {
                      setSortField(field)
                      setSortDirection(direction)
                    }}
                  />
                </div>
              </TooltipTrigger>
              <TooltipContent>Sorts the runs on this page</TooltipContent>
            </Tooltip>
            {fromCaseTask ? (
              hasFilters && <ClearFiltersButton onClick={resetFilters} />
            ) : (
              <SavedViewActions
                controls={controls}
                editor={editor}
                hasFilters={hasFilters}
                clearFilters={resetFilters}
              />
            )}
          </>
        }
      >
        <>
          {runs.length > 0 && (
            <button
              type="button"
              onClick={handleSelectAllVisible}
              className="flex h-6 w-7 shrink-0 items-center justify-center"
              aria-label={allVisibleSelected ? "Deselect all" : "Select all"}
              title={allVisibleSelected ? "Deselect all" : "Select all"}
            >
              <span
                className={cn(
                  "flex size-4 shrink-0 items-center justify-center rounded-sm border transition-colors",
                  allVisibleSelected
                    ? "border-primary bg-primary text-primary-foreground"
                    : "border-muted-foreground/40 bg-transparent"
                )}
              >
                {allVisibleSelected && <Check className="size-3" aria-hidden />}
              </span>
            </button>
          )}

          <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <legend className="sr-only">Run filters</legend>
            {relation !== "all" && (
              <CaseMultiFilterChip
                label="Relation"
                icon={<SignalIcon className={FILTER_ICON_CLASS} />}
                noun="relations"
                options={RELATION_FILTER_OPTIONS}
                value={[relation]}
                onChange={setRelationFilter}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            )}
            {statusFilter.length > 0 && (
              <CaseMultiFilterChip
                label="Status"
                icon={<SignalIcon className={FILTER_ICON_CLASS} />}
                noun="statuses"
                options={STATUS_FILTER_OPTIONS}
                value={statusFilter}
                onChange={setStatuses}
                mode={statusMode}
                onModeChange={setStatusMode}
              />
            )}
            {triggerFilter.length > 0 && (
              <CaseMultiFilterChip
                label="Trigger"
                icon={<WebhookIcon className={FILTER_ICON_CLASS} />}
                noun="triggers"
                options={TRIGGER_FILTER_OPTIONS}
                value={triggerFilter}
                onChange={(value) => setTriggerFilter(value as TriggerType[])}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            )}
            {userFilter.length > 0 && (
              <CaseMultiFilterChip
                label="User"
                icon={<UserIcon className={FILTER_ICON_CLASS} />}
                noun="users"
                options={userFilterOptions}
                value={userFilter}
                onChange={setSingleUserFilter}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            )}
            {startTimeLabel && (
              <CaseCustomFilterChip
                label="Start time"
                icon={<CalendarIcon className={FILTER_ICON_CLASS} />}
                summary={startTimeLabel}
                onRemove={() =>
                  setStartTimeFilter(createDefaultTimeFilterState())
                }
              >
                {(onDone) => (
                  <TimeFilterForm
                    value={startTimeFilter}
                    onChange={setStartTimeFilter}
                    onDone={onDone}
                  />
                )}
              </CaseCustomFilterChip>
            )}
            {closeTimeLabel && (
              <CaseCustomFilterChip
                label="End time"
                icon={<CalendarIcon className={FILTER_ICON_CLASS} />}
                summary={closeTimeLabel}
                onRemove={() =>
                  setCloseTimeFilter(createDefaultTimeFilterState())
                }
              >
                {(onDone) => (
                  <TimeFilterForm
                    value={closeTimeFilter}
                    onChange={setCloseTimeFilter}
                    onDone={onDone}
                  />
                )}
              </CaseCustomFilterChip>
            )}
            {durationLabel && (
              <CaseCustomFilterChip
                label="Duration"
                icon={<Clock3Icon className={FILTER_ICON_CLASS} />}
                summary={durationLabel}
                onRemove={() =>
                  setDuration({ minSeconds: null, maxSeconds: null })
                }
              >
                {() => (
                  <DurationFilterForm
                    minSeconds={durationMinSeconds}
                    maxSeconds={durationMaxSeconds}
                    onChange={setDuration}
                  />
                )}
              </CaseCustomFilterChip>
            )}

            <CaseAddFilterMenu
              properties={filterProperties}
              showLabel={!hasFilterChips}
            />

            {selectedCount > 0 ? (
              <>
                <button
                  type="button"
                  className={cn(
                    "inline-flex h-6 items-center rounded-md border px-2 text-xs font-medium transition-colors",
                    "border-orange-500/40 bg-orange-500/10 text-orange-700 hover:bg-orange-500/15 dark:text-orange-300",
                    "disabled:cursor-not-allowed disabled:opacity-50"
                  )}
                  disabled={selectedRunningCount === 0 || isMutating}
                  onClick={() => setBulkCancelConfirmOpen(true)}
                >
                  Cancel selected ({selectedRunningCount})
                </button>

                <button
                  type="button"
                  className={cn(
                    "inline-flex h-6 items-center rounded-md border px-2 text-xs font-medium transition-colors",
                    "border-rose-500/40 bg-rose-500/10 text-rose-700 hover:bg-rose-500/15 dark:text-rose-300",
                    "disabled:cursor-not-allowed disabled:opacity-50"
                  )}
                  disabled={selectedRunningCount === 0 || isMutating}
                  onClick={() => setBulkTerminateConfirmOpen(true)}
                >
                  Terminate selected ({selectedRunningCount})
                </button>

                <button
                  type="button"
                  className={cn(
                    "inline-flex h-6 items-center rounded-md border px-2 text-xs font-medium transition-colors",
                    "border-blue-500/40 bg-blue-500/10 text-blue-700 hover:bg-blue-500/15 dark:text-blue-300",
                    "disabled:cursor-not-allowed disabled:opacity-50"
                  )}
                  disabled={isMutating}
                  onClick={openBulkResetDialog}
                >
                  Reset selected ({selectedCount})
                </button>
              </>
            ) : null}
          </fieldset>
        </>
      </PageFilterBar>

      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <div className="flex h-full items-center justify-center">
            <CenteredSpinner />
          </div>
        ) : runs.length === 0 ? (
          <ListEmptyState
            icon={ListVideoIcon}
            title="No runs found"
            description="Runs that match your search and filters show up here."
          />
        ) : (
          sortedRuns.map((run) => (
            <WorkflowRunItem
              key={run.id}
              run={run}
              checked={selectedExecutionIds.has(run.id)}
              onCheckedChange={(checked) =>
                handleToggleRunSelection(run.id, checked)
              }
              onCancel={handleCancelRun}
              onTerminate={handleTerminateRun}
              onReset={openSingleResetDialog}
              columns={columns}
            />
          ))
        )}
      </div>

      <ResetWorkflowRunDialog
        open={resetDialogOpen}
        onOpenChange={setResetDialogOpen}
        executionCount={resetTargetExecutionIds.length}
        resetPoints={resetPoints ?? []}
        resetPointsLoading={resetPointsLoading}
        isSubmitting={isResetting || isBulkResetting}
        onSubmit={handleResetSubmit}
      />

      <AlertDialog
        open={bulkCancelConfirmOpen}
        onOpenChange={setBulkCancelConfirmOpen}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Cancel selected runs</AlertDialogTitle>
            <AlertDialogDescription>
              This will request cancellation for {selectedRunningCount} running
              run(s). Non-running runs are ignored.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isBulkCanceling}>
              Keep runs
            </AlertDialogCancel>
            <AlertDialogAction
              disabled={isBulkCanceling || selectedRunningCount === 0}
              onClick={(event) => {
                event.preventDefault()
                void handleBulkCancelSelected()
              }}
            >
              {isBulkCanceling ? "Canceling..." : "Cancel runs"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={bulkTerminateConfirmOpen}
        onOpenChange={setBulkTerminateConfirmOpen}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Terminate selected runs</AlertDialogTitle>
            <AlertDialogDescription>
              This will immediately terminate {selectedRunningCount} running
              run(s). This action cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isBulkTerminating}>
              Keep runs
            </AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={isBulkTerminating || selectedRunningCount === 0}
              onClick={(event) => {
                event.preventDefault()
                void handleBulkTerminateSelected()
              }}
            >
              {isBulkTerminating ? "Terminating..." : "Terminate runs"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
