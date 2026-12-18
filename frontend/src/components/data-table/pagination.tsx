import type { Table } from "@tanstack/react-table"
import {
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"

export interface ServerSidePaginationProps {
  currentPage: number
  hasNextPage: boolean
  hasPreviousPage: boolean
  pageSize: number
  totalEstimate?: number
  startItem?: number
  endItem?: number
  onNextPage: () => void
  onPreviousPage: () => void
  onFirstPage: () => void
  onPageSizeChange: (pageSize: number) => void
  onSortingChange?: (
    columnId: string,
    direction: "asc" | "desc" | false
  ) => void
  isLoading?: boolean
}

/** Nouns used for item counts in a data table. */
export type DataTableItemLabel = string | { singular: string; plural: string }

interface DataTablePaginationProps<TData> {
  itemLabel?: DataTableItemLabel
  table: Table<TData>
  showSelectedRows?: boolean
  serverSide?: ServerSidePaginationProps
  /** Set to `false` to show the row count alone. */
  paginate?: boolean
}

const PAGE_SIZE_OPTIONS: readonly number[] = [10, 20, 50, 75, 100]

function countLabel(itemLabel: DataTableItemLabel, count: number): string {
  if (typeof itemLabel === "string") {
    return count === 1 ? itemLabel : `${itemLabel}s`
  }
  return count === 1 ? itemLabel.singular : itemLabel.plural
}

/**
 * The row count and Prev / Next pair of a data table. It sits at the right of
 * the table's toolbar, the same place list pages keep theirs.
 */
export function DataTablePageControls<TData>({
  table,
  showSelectedRows,
  serverSide,
  paginate = true,
  itemLabel = "row",
}: DataTablePaginationProps<TData>) {
  const filteredCount = table.getFilteredRowModel().rows.length
  let count = (
    <ListCount
      count={filteredCount}
      label={countLabel(itemLabel, filteredCount)}
    />
  )
  if (showSelectedRows) {
    count = (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {table.getFilteredSelectedRowModel().rows.length} of {filteredCount}{" "}
        {countLabel(itemLabel, filteredCount)} selected
      </span>
    )
  } else if (
    serverSide?.startItem &&
    serverSide.endItem &&
    serverSide.totalEstimate
  ) {
    count = (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {serverSide.startItem}-{serverSide.endItem} of{" "}
        {serverSide.totalEstimate}{" "}
        {countLabel(itemLabel, serverSide.totalEstimate)}
      </span>
    )
  } else if (serverSide?.totalEstimate) {
    count = (
      <ListCount
        count={serverSide.totalEstimate}
        label={countLabel(itemLabel, serverSide.totalEstimate)}
      />
    )
  }

  if (!paginate) {
    return count
  }

  return (
    <>
      {count}
      <ListPagination
        hasPreviousPage={
          serverSide ? serverSide.hasPreviousPage : table.getCanPreviousPage()
        }
        hasNextPage={
          serverSide ? serverSide.hasNextPage : table.getCanNextPage()
        }
        onPreviousPage={() => {
          if (serverSide) {
            serverSide.onPreviousPage()
          } else {
            table.previousPage()
          }
        }}
        onNextPage={() => {
          if (serverSide) {
            serverSide.onNextPage()
          } else {
            table.nextPage()
          }
        }}
        isLoading={serverSide?.isLoading}
      />
    </>
  )
}

/** The page-size select at the trailing end of a data table's filter row. */
export function DataTableLimitSelect<TData>({
  table,
  serverSide,
}: Omit<DataTablePaginationProps<TData>, "showSelectedRows">) {
  return (
    <ListLimitSelect
      value={serverSide?.pageSize ?? table.getState().pagination.pageSize}
      onChange={(pageSize) => {
        if (serverSide) {
          serverSide.onPageSizeChange(pageSize)
        } else {
          table.setPageSize(pageSize)
        }
      }}
      options={PAGE_SIZE_OPTIONS}
      disabled={serverSide?.isLoading}
    />
  )
}
