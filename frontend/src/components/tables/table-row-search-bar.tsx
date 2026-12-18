"use client"

import type { ReactNode } from "react"
import type { TableColumnRead } from "@/client"
import { ListHeaderSearch } from "@/components/list-header-search"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"

/** Props for {@link TableRowSearchBar}. */
export interface TableRowSearchBarProps {
  /** The columns the API can search; the select's options. */
  searchableColumns: readonly TableColumnRead[]
  /** The term as typed. */
  term: string
  onTermChange: (term: string) => void
  /** Name of the searched column, or null when there is none to search. */
  column: string | null
  onColumnChange: (column: string) => void
  /** Row count to show on the right; omitted when no true count is known. */
  rowCount?: number
  selectAll?: ReactNode
  pagination: ReactNode
}

/**
 * The table detail toolbar: search and count above selection, search scope,
 * and pagination.
 */
export function TableRowSearchBar({
  searchableColumns,
  term,
  onTermChange,
  column,
  onColumnChange,
  rowCount,
  selectAll,
  pagination,
}: TableRowSearchBarProps) {
  const canSearch = searchableColumns.length > 0

  return (
    <>
      <PageToolbar
        actions={
          rowCount !== undefined && rowCount > 0 ? (
            <span className="text-xs text-muted-foreground tabular-nums">
              {rowCount} {rowCount === 1 ? "row" : "rows"}
            </span>
          ) : undefined
        }
      >
        <ListHeaderSearch
          aria-label="Search rows"
          placeholder={
            canSearch ? "Search rows..." : "No text columns to search"
          }
          value={term}
          maxLength={1000}
          onChange={(event) => onTermChange(event.target.value)}
          disabled={!canSearch}
        />
      </PageToolbar>
      <PageFilterBar selection={{ selectAll }} trailing={pagination}>
        {canSearch && column && (
          <Select value={column} onValueChange={onColumnChange}>
            <SelectTrigger
              aria-label="Column to search"
              className="h-6 w-auto max-w-48 gap-1.5 px-2 text-xs font-medium shadow-none"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent align="end">
              {searchableColumns.map((option) => (
                <SelectItem key={option.id} value={option.name}>
                  {option.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
      </PageFilterBar>
    </>
  )
}
