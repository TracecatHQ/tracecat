"use client"

import {
  ArrowDownIcon,
  ArrowUpIcon,
  ChevronDown,
  SlidersHorizontalIcon,
} from "lucide-react"
import type { ReactNode } from "react"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"
import { cn } from "@/lib/utils"

/** One field a list can be sorted by. */
export interface ListSortOption<T extends string> {
  value: T
  label: string
  icon: ReactNode
}

/** The "Sort by" field select with its direction toggle. */
export function ListSortSelect<T extends string>({
  options,
  field,
  direction,
  onChange,
}: {
  options: ListSortOption<T>[]
  field: T
  direction: "asc" | "desc"
  onChange: (field: T, direction: "asc" | "desc") => void
}) {
  const selectedLabel =
    options.find((option) => option.value === field)?.label ?? ""
  return (
    <div className="inline-flex items-center rounded-md border border-input bg-transparent">
      <Select
        value={field}
        onValueChange={(next) => onChange(next as T, direction)}
      >
        <SelectTrigger
          aria-label="Sort field"
          className="h-6 w-[140px] rounded-r-none border-0 bg-transparent px-2 text-xs font-medium shadow-none focus:ring-1 focus:ring-inset focus:ring-ring"
        >
          <span className="text-muted-foreground">Sort by</span>
          <span className="text-foreground">{selectedLabel}</span>
        </SelectTrigger>
        <SelectContent align="start">
          {options.map((option) => (
            <SelectItem
              key={option.value}
              value={option.value}
              textValue={option.label}
            >
              <span className="flex items-center gap-2">
                {option.icon}
                <span>{option.label}</span>
              </span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <button
        type="button"
        className="flex h-6 w-7 items-center justify-center border-l border-input text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground"
        onClick={() => onChange(field, direction === "asc" ? "desc" : "asc")}
        aria-label={direction === "asc" ? "Sort ascending" : "Sort descending"}
      >
        {direction === "asc" ? (
          <ArrowUpIcon className="size-3.5" />
        ) : (
          <ArrowDownIcon className="size-3.5" />
        )}
      </button>
    </div>
  )
}

/** One optional column a list can show. */
export interface ListColumnOption {
  id: string
  label: string
  icon: ReactNode
}

/** The "Display" button: choose which optional columns a list shows. */
export function ListColumnPicker({
  options,
  visibleColumnIds,
  onToggle,
}: {
  options: ListColumnOption[]
  visibleColumnIds: string[]
  onToggle: (columnId: string) => void
}) {
  const selectedCount = options.filter((option) =>
    visibleColumnIds.includes(option.id)
  ).length
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="flex h-6 items-center gap-1.5 rounded-md border border-input bg-transparent px-2 text-xs font-medium transition-colors hover:bg-muted/50"
        >
          <SlidersHorizontalIcon className="size-3.5 text-muted-foreground" />
          <span>Display</span>
          <ChevronDown className="size-3 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="w-72 p-0 shadow-sm" align="end" sideOffset={4}>
        <div className="space-y-2 px-3 py-2.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>Columns</span>
            <span className="tabular-nums">
              {selectedCount}/{options.length}
            </span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {options.map((option) => {
              const isSelected = visibleColumnIds.includes(option.id)
              return (
                <button
                  key={option.id}
                  type="button"
                  aria-pressed={isSelected}
                  onClick={() => onToggle(option.id)}
                  className={cn(
                    "flex h-6 items-center gap-1.5 rounded-md border px-2 text-xs transition-colors",
                    isSelected
                      ? "border-input bg-muted text-foreground"
                      : "border-transparent text-muted-foreground hover:bg-muted/50 hover:text-foreground"
                  )}
                >
                  {option.icon}
                  {option.label}
                </button>
              )
            })}
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}
