"use client"

import { LayoutListIcon } from "lucide-react"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"

/** One table a {@link TableViewSelect} can switch to. */
export interface TableViewOption<TValue extends string> {
  value: TValue
  label: string
}

/** Props for {@link TableViewSelect}. */
export interface TableViewSelectProps<TValue extends string> {
  value: TValue
  options: readonly TableViewOption<TValue>[]
  onChange: (value: TValue) => void
}

/**
 * The view control of a table toolbar: switches between the tables that share
 * one settings page, such as members, roles, and groups.
 */
export function TableViewSelect<TValue extends string>({
  value,
  options,
  onChange,
}: TableViewSelectProps<TValue>) {
  const selected = options.find((option) => option.value === value)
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
        aria-label="View"
        className="h-6 w-auto gap-1.5 rounded-md px-2 text-xs font-medium shadow-none"
      >
        <LayoutListIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <span className="text-muted-foreground">View</span>
        <span className="whitespace-nowrap">{selected?.label}</span>
      </SelectTrigger>
      <SelectContent align="end">
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
