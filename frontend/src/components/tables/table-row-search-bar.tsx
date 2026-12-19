"use client"

import { Columns3Icon } from "lucide-react"
import type { ReactNode } from "react"
import type { TableColumnRead } from "@/client"
import {
  IconFilterSelect,
  ListCount,
} from "@/components/dashboard/list-controls"
import { ListHeaderSearch } from "@/components/list-header-search"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"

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
 * The table detail toolbar: search, count, pagination, and the column-scope
 * select; row selection below.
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
          <>
            {rowCount !== undefined && rowCount > 0 ? (
              <ListCount
                count={rowCount}
                label={rowCount === 1 ? "row" : "rows"}
              />
            ) : null}
            {pagination}
            {canSearch && column ? (
              <IconFilterSelect
                label="Column"
                icon={Columns3Icon}
                value={column}
                options={searchableColumns.map(({ name }) => ({
                  value: name,
                  label: name,
                }))}
                onChange={onColumnChange}
              />
            ) : null}
          </>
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
      {selectAll ? (
        <PageFilterBar selection={{ selectAll }}>{null}</PageFilterBar>
      ) : null}
    </>
  )
}
