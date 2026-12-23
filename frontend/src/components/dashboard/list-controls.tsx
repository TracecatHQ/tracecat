"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import { ChevronLeft, ChevronRight, FolderIcon, ListIcon } from "lucide-react"
import { type ComponentType, useMemo } from "react"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { cn } from "@/lib/utils"

/** One choice of an {@link IconFilterSelect}. */
export interface IconFilterSelectOption<TValue extends string = string> {
  value: TValue
  label: string
}

/** Props for {@link IconFilterSelect}. */
export interface IconFilterSelectProps<TValue extends string> {
  label: string
  icon: ComponentType<{ className?: string }>
  value: TValue
  options: ReadonlyArray<IconFilterSelectOption<TValue>>
  onChange: (next: TValue) => void
  /** The label shows only while this value is selected, e.g. the "all" value. */
  showLabelWhenValue?: TValue
  className?: string
}

/**
 * The Workflows-style single-choice filter for a `PageFilterBar`: a muted
 * icon and label, then the selected value. Its width fits the widest option,
 * so the row does not shift as the value changes.
 */
export function IconFilterSelect<TValue extends string>({
  label,
  icon: Icon,
  value,
  options,
  onChange,
  showLabelWhenValue,
  className,
}: IconFilterSelectProps<TValue>) {
  const selectedLabel =
    options.find((option) => option.value === value)?.label ?? options[0]?.label
  const shouldShowLabel =
    showLabelWhenValue === undefined || value === showLabelWhenValue
  const showLabelOptionText =
    showLabelWhenValue === undefined
      ? ""
      : (options.find((option) => option.value === showLabelWhenValue)?.label ??
        "")
  const widestContentLength = useMemo(() => {
    const widestOption = options.reduce(
      (maxLength, option) => Math.max(maxLength, option.label.length),
      0
    )
    if (showLabelWhenValue === undefined) {
      return label.length + 1 + widestOption
    }
    return Math.max(
      widestOption,
      `${label} ${showLabelOptionText}`.trim().length
    )
  }, [label, options, showLabelOptionText, showLabelWhenValue])
  const triggerStyle = useMemo(
    () => ({
      width: `calc(${widestContentLength + 1}ch + 3.5rem)`,
    }),
    [widestContentLength]
  )

  return (
    <Select
      value={value}
      onValueChange={(nextValue) => {
        const next = options.find((option) => option.value === nextValue)
        if (next) {
          onChange(next.value)
        }
      }}
    >
      <SelectTrigger
        aria-label={label}
        className={cn(
          "h-6 w-auto max-w-[260px] rounded-md px-2 text-xs font-medium",
          className
        )}
        style={triggerStyle}
      >
        <div className="flex shrink-0 items-center gap-1.5 whitespace-nowrap text-muted-foreground">
          <Icon className="size-3.5 shrink-0" />
          {shouldShowLabel ? (
            <div className="whitespace-nowrap">{label}</div>
          ) : null}
        </div>
        <div className="ml-auto min-w-0 truncate whitespace-nowrap text-foreground">
          {selectedLabel}
        </div>
      </SelectTrigger>
      <SelectContent align="start">
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

/** The muted "12 workflows" count at the right of a `PageToolbar`. */
export function ListCount({ count, label }: { count: number; label: string }) {
  return (
    <span className="whitespace-nowrap text-xs text-muted-foreground">
      {count} {label}
    </span>
  )
}

/** Props for {@link ListPagination}. */
export interface ListPaginationProps {
  hasPreviousPage: boolean
  hasNextPage: boolean
  onPreviousPage: () => void
  onNextPage: () => void
  isLoading?: boolean
}

const PAGINATION_BUTTON_CLASS =
  "inline-flex h-7 items-center gap-1 px-1 text-xs text-muted-foreground transition-colors"

/** The Prev / Next pair that follows the count in a `PageToolbar`. */
export function ListPagination({
  hasPreviousPage,
  hasNextPage,
  onPreviousPage,
  onNextPage,
  isLoading = false,
}: ListPaginationProps) {
  return (
    <>
      <button
        type="button"
        className={cn(
          PAGINATION_BUTTON_CLASS,
          hasPreviousPage
            ? "hover:text-foreground"
            : "cursor-not-allowed opacity-50"
        )}
        onClick={onPreviousPage}
        disabled={!hasPreviousPage || isLoading}
        aria-label="Previous page"
      >
        <ChevronLeft className="size-3.5" />
        <span>Prev</span>
      </button>
      <button
        type="button"
        className={cn(
          PAGINATION_BUTTON_CLASS,
          hasNextPage
            ? "hover:text-foreground"
            : "cursor-not-allowed opacity-50"
        )}
        onClick={onNextPage}
        disabled={!hasNextPage || isLoading}
        aria-label="Next page"
      >
        <span>Next</span>
        <ChevronRight className="size-3.5" />
      </button>
    </>
  )
}

/** The ghost "Reset" button that ends the filters of a `PageFilterBar`. */
export function FilterResetButton({ onReset }: { onReset: () => void }) {
  return (
    <button
      type="button"
      onClick={onReset}
      className="flex h-6 items-center gap-1.5 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
    >
      Reset
      <Cross2Icon className="size-3" />
    </button>
  )
}

const DEFAULT_LIMIT_OPTIONS: readonly number[] = [10, 20, 50]

/** The page-size select at the trailing end of a `PageFilterBar`. */
export function ListLimitSelect({
  value,
  onChange,
  options = DEFAULT_LIMIT_OPTIONS,
  disabled = false,
}: {
  value: number
  onChange: (limit: number) => void
  options?: readonly number[]
  disabled?: boolean
}) {
  return (
    <Select
      value={`${value}`}
      onValueChange={(next) => onChange(Number(next))}
      disabled={disabled}
    >
      <SelectTrigger className="h-6 w-auto gap-1.5 rounded-md px-2 text-xs font-medium">
        <span className="text-muted-foreground">Limit</span>
        <SelectValue />
      </SelectTrigger>
      <SelectContent align="end">
        {options.map((option) => (
          <SelectItem key={option} value={`${option}`}>
            {option}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

/** How a catalog lays out its items: a flat list or a folder tree. */
export type ListViewMode = "list" | "folders"

const VIEW_OPTIONS: Array<{
  value: ListViewMode
  label: string
  icon: ComponentType<{ className?: string }>
}> = [
  { value: "list", label: "List", icon: ListIcon },
  { value: "folders", label: "Folders", icon: FolderIcon },
]

/** The "View" select (list or folders) that leads a `PageFilterBar`. */
export function ListViewSelect({
  value,
  onChange,
}: {
  value: ListViewMode
  onChange: (view: ListViewMode) => void
}) {
  const selected =
    VIEW_OPTIONS.find((option) => option.value === value) ?? VIEW_OPTIONS[0]
  const Icon = selected.icon
  return (
    <Select
      value={value}
      onValueChange={(next) => {
        const option = VIEW_OPTIONS.find((item) => item.value === next)
        if (option) onChange(option.value)
      }}
    >
      <SelectTrigger
        aria-label="View"
        className="h-6 w-[138px] rounded-md px-2 pl-0 text-xs font-medium group-data-[has-selection=true]/filter:pl-0"
      >
        <div className="flex items-center gap-1.5 text-muted-foreground">
          <Icon className="size-3.5" />
          <span>View</span>
        </div>
        <SelectValue placeholder={selected.label} />
      </SelectTrigger>
      <SelectContent align="start">
        {VIEW_OPTIONS.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
