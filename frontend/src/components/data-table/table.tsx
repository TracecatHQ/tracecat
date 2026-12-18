"use client"

import {
  type Column,
  type ColumnDef,
  type ColumnFiltersState,
  flexRender,
  getCoreRowModel,
  getFacetedRowModel,
  getFacetedUniqueValues,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  type Row,
  type RowData,
  type SortingState,
  type TableState,
  useReactTable,
  type VisibilityState,
} from "@tanstack/react-table"
import { AlertTriangleIcon } from "lucide-react"
import Link from "next/link"
import * as React from "react"
import AuxClickMenu, {
  type AuxClickMenuOptionProps,
} from "@/components/aux-click-menu"
import {
  DataTableToolbar,
  type ServerSidePaginationProps,
} from "@/components/data-table"
import {
  isTableMultiFilterValue,
  matchesTableMultiFilter,
} from "@/components/filters/multi-filter"
import {
  ListEmptyState,
  splitEmptyMessage,
} from "@/components/list-empty-state"
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PAGE_TABLE_CELL_GUTTER_CLASS,
  PAGE_TABLE_FIRST_DATA_CELL_GUTTER_CLASS,
} from "@/components/page-toolbar"
import { RowMenuTarget } from "@/components/ui/row-menu"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useLocalStorage } from "@/hooks/use-local-storage"
import { cn } from "@/lib/utils"

import type { DataTableToolbarProps } from "./toolbar"

declare module "@tanstack/react-table" {
  interface ColumnMeta<TData extends RowData, TValue> {
    headerClassName?: string
    headerStyle?: React.CSSProperties
    cellClassName?: string
    cellStyle?: React.CSSProperties
  }
}

export type TableCol<TData> = {
  table: ReturnType<typeof useReactTable<TData>>
  column: Column<TData>
}
interface DataTableProps<TData, TValue> {
  columns: ColumnDef<TData, TValue>[]
  data?: TData[]
  getRowId?: (originalRow: TData, index: number, parent?: Row<TData>) => string
  onClickRow?: (row: Row<TData>) => () => void
  getRowHref?: (row: Row<TData>) => string | undefined
  toolbarProps?: DataTableToolbarProps<TData>
  tableHeaderAuxOptions?: AuxClickMenuOptionProps<TableCol<TData>>[]
  isLoading?: boolean
  error?: Error | null
  emptyMessage?: string
  errorMessage?: string
  showSelectedRows?: boolean
  initialSortingState?: SortingState
  initialColumnVisibility?: VisibilityState
  tableId?: string
  onDeleteRows?: (selectedRows: Row<TData>[]) => Promise<void> | void
  onSelectionChange?: (selectedRows: Row<TData>[]) => void
  serverSidePagination?: ServerSidePaginationProps
  clearSelectionTrigger?: number
}

/** Page size of a table that shows every row at once. */
const UNPAGINATED_PAGE_SIZE = 10_000

export function DataTable<TData, TValue>({
  columns,
  data,
  getRowId,
  onClickRow,
  getRowHref,
  toolbarProps,
  tableHeaderAuxOptions,
  isLoading,
  error,
  emptyMessage,
  errorMessage,
  showSelectedRows = false,
  initialSortingState: initialSorting = [],
  initialColumnVisibility,
  tableId,
  onDeleteRows,
  onSelectionChange,
  serverSidePagination,
  clearSelectionTrigger,
}: DataTableProps<TData, TValue>) {
  const [tableState, setTableState] = useLocalStorage<Partial<TableState>>(
    `table-state:${tableId}`,
    {
      sorting: initialSorting,
      columnVisibility: initialColumnVisibility,
    }
  )

  const [columnFilters, setColumnFilters] = React.useState<ColumnFiltersState>(
    tableState.columnFilters ?? []
  )
  const [rowSelection, setRowSelection] = React.useState(
    tableState.rowSelection ?? {}
  )
  const [columnVisibility, setColumnVisibility] =
    React.useState<VisibilityState>(tableState.columnVisibility ?? {})
  const [sorting, setSorting] = React.useState<SortingState>(
    tableState.sorting ?? []
  )

  React.useEffect(() => {
    if (tableId) {
      setTableState({
        ...tableState,
        columnFilters,
        sorting,
        rowSelection,
        columnVisibility,
      })
    }
  }, [columnFilters, sorting, rowSelection, columnVisibility])

  const table = useReactTable({
    data: data || [],
    columns,
    defaultColumn: {
      filterFn: (row, columnId, filterValue) => {
        if (isTableMultiFilterValue(filterValue)) {
          return matchesTableMultiFilter(row.getValue(columnId), filterValue)
        }
        const search = String(filterValue ?? "").toLowerCase()
        if (!search) {
          return true
        }
        return String(row.getValue(columnId) ?? "")
          .toLowerCase()
          .includes(search)
      },
    },
    state: {
      sorting,
      columnVisibility,
      rowSelection,
      columnFilters,
      ...(serverSidePagination && {
        pagination: {
          pageIndex: serverSidePagination.currentPage,
          pageSize: serverSidePagination.pageSize,
        },
      }),
    },
    initialState: {
      pagination: {
        pageSize:
          serverSidePagination?.pageSize ??
          (toolbarProps?.paginate === false ? UNPAGINATED_PAGE_SIZE : 10),
        pageIndex: serverSidePagination?.currentPage ?? 0,
      },
    },
    enableRowSelection: true,
    getRowId,
    onRowSelectionChange: setRowSelection,
    onSortingChange: setSorting,
    onColumnFiltersChange: setColumnFilters,
    onColumnVisibilityChange: setColumnVisibility,
    getCoreRowModel: getCoreRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFacetedRowModel: getFacetedRowModel(),
    getFacetedUniqueValues: getFacetedUniqueValues(),
    manualPagination: !!serverSidePagination,
    manualSorting: !!serverSidePagination,
    pageCount: serverSidePagination ? -1 : undefined,
  })

  // Notify parent of selection changes
  React.useEffect(() => {
    if (onSelectionChange) {
      const selectedRows = table.getFilteredSelectedRowModel().rows
      onSelectionChange(selectedRows)
    }
  }, [rowSelection, onSelectionChange, table])

  React.useEffect(() => {
    if (clearSelectionTrigger === undefined) return
    setRowSelection({})
  }, [clearSelectionTrigger])

  // Notify parent of sorting changes for server-side pagination
  React.useEffect(() => {
    if (serverSidePagination?.onSortingChange && sorting.length > 0) {
      const sort = sorting[0]
      serverSidePagination.onSortingChange(sort.id, sort.desc ? "desc" : "asc")
    } else if (serverSidePagination?.onSortingChange && sorting.length === 0) {
      serverSidePagination.onSortingChange("", false)
    }
  }, [sorting])

  // Handle initial sync when data is first loaded
  const [hasData, setHasData] = React.useState(false)
  React.useEffect(() => {
    if (data && data.length > 0 && !hasData) {
      setHasData(true)
      if (onSelectionChange && Object.keys(rowSelection).length > 0) {
        // Force a sync of the initial selection
        const selectedRows = table.getFilteredSelectedRowModel().rows
        onSelectionChange(selectedRows)
      }
    }
  }, [data, hasData, rowSelection, onSelectionChange, table])

  return (
    <div>
      <div className="w-full">
        {toolbarProps && (
          <DataTableToolbar
            table={table}
            {...toolbarProps}
            onDeleteRows={onDeleteRows}
            showSelectedRows={showSelectedRows}
            serverSidePagination={serverSidePagination}
          />
        )}
        <div
          className={cn(
            "w-full border-b border-border/50",
            PAGE_LIST_ROW_TRAILING_GUTTER_CLASS
          )}
        >
          <Table>
            <TableHeader>
              {table.getHeaderGroups().map((headerGroup) => (
                <TableRow
                  key={headerGroup.id}
                  className="h-9 hover:bg-transparent"
                >
                  {headerGroup.headers.map((header, headerIndex) => {
                    const columnMeta = header.column.columnDef.meta
                    const isFirstDataColumnAfterSelection =
                      headerIndex === 1 &&
                      headerGroup.headers[0]?.column.id === "select"

                    return (
                      <AuxClickMenu
                        key={header.id}
                        options={tableHeaderAuxOptions}
                        data={{ table, column: header.column }}
                      >
                        <TableHead
                          colSpan={header.colSpan}
                          className={cn(
                            "h-9 px-3 text-xs",
                            PAGE_TABLE_CELL_GUTTER_CLASS,
                            isFirstDataColumnAfterSelection &&
                              PAGE_TABLE_FIRST_DATA_CELL_GUTTER_CLASS,
                            header.column.id?.toString().toLowerCase() ===
                              "actions" && "text-right",
                            columnMeta?.headerClassName
                          )}
                          style={columnMeta?.headerStyle}
                        >
                          {header.isPlaceholder
                            ? null
                            : header.column.id?.toString().toLowerCase() ===
                                "actions"
                              ? null
                              : flexRender(
                                  header.column.columnDef.header,
                                  header.getContext()
                                )}
                        </TableHead>
                      </AuxClickMenu>
                    )
                  })}
                </TableRow>
              ))}
            </TableHeader>
            <TableBody>
              <TableContents
                isLoading={isLoading}
                error={error}
                table={table}
                colSpan={columns.length}
                onClickRow={onClickRow}
                getRowHref={getRowHref}
                emptyMessage={emptyMessage}
                errorMessage={errorMessage}
                pageSize={
                  serverSidePagination?.pageSize ??
                  table.getState().pagination.pageSize
                }
              />
            </TableBody>
          </Table>
        </div>
      </div>
    </div>
  )
}

function TableContents<TData>({
  isLoading,
  error,
  table,
  colSpan,
  onClickRow,
  getRowHref,
  emptyMessage = "No results.",
  errorMessage = "Failed to fetch data",
  pageSize,
}: {
  isLoading?: boolean
  error?: Error | null
  table: ReturnType<typeof useReactTable<TData>>
  colSpan: number
  onClickRow?: (row: Row<TData>) => () => void
  getRowHref?: (row: Row<TData>) => string | undefined
  emptyMessage?: string
  errorMessage?: string
  pageSize?: number
}) {
  if (isLoading) {
    // Show skeleton rows equivalent to page size
    const skeletonRowCount = pageSize || 10
    return (
      <>
        {Array.from({ length: skeletonRowCount }).map((_, index) => (
          <TableRow
            key={`skeleton-${index}`}
            className="h-11 border-border/50 hover:bg-transparent"
          >
            {Array.from({ length: colSpan }).map((_, cellIndex) => (
              <TableCell
                key={`skeleton-cell-${cellIndex}`}
                className="px-3 py-2"
              >
                <Skeleton className="h-4 w-full" />
              </TableCell>
            ))}
          </TableRow>
        ))}
      </>
    )
  }
  if (error) {
    return (
      <TableRow>
        <TableCell
          colSpan={colSpan}
          className="font-sm h-24 text-center text-xs text-muted-foreground"
        >
          <div className="flex items-center justify-center">
            <AlertTriangleIcon className="mr-2 size-4 fill-rose-500 stroke-white" />
            <span>{errorMessage}</span>
          </div>
        </TableCell>
      </TableRow>
    )
  }

  if (table.getRowModel().rows?.length === 0) {
    const { columnFilters, globalFilter } = table.getState()
    const isFiltered = columnFilters.length > 0 || Boolean(globalFilter)
    const { title, description } = splitEmptyMessage(emptyMessage)
    const fallback = isFiltered
      ? "Try a different search or clear your filters."
      : "Nothing has been added here yet."
    return (
      <TableRow className="hover:bg-transparent">
        <TableCell colSpan={colSpan} className="p-0">
          <ListEmptyState title={title} description={description ?? fallback} />
        </TableCell>
      </TableRow>
    )
  }
  return (
    <>
      {table.getRowModel().rows.map((row) => {
        const href = getRowHref?.(row)

        return (
          <RowMenuTarget key={row.id}>
            <TableRow
              data-state={row.getIsSelected() && "selected"}
              onClick={!href ? onClickRow?.(row) : undefined}
              className={cn(
                "h-11 border-border/50",
                (href || onClickRow) && "cursor-pointer"
              )}
            >
              {row.getVisibleCells().map((cell, cellIndex) => {
                const columnId = cell.column.id?.toString().toLowerCase()
                const isActionsCol = columnId === "actions"
                const isSelectCol = columnId === "select"
                const isFirstDataCellAfterSelection =
                  cellIndex === 1 &&
                  row.getVisibleCells()[0]?.column.id === "select"
                const columnMeta = cell.column.columnDef.meta
                const cellClassName = cn(
                  "px-3 py-2",
                  PAGE_TABLE_CELL_GUTTER_CLASS,
                  isFirstDataCellAfterSelection &&
                    PAGE_TABLE_FIRST_DATA_CELL_GUTTER_CLASS,
                  columnMeta?.cellClassName
                )

                const content = flexRender(
                  cell.column.columnDef.cell,
                  cell.getContext()
                )

                // For action and select columns, don't wrap in Link
                if (isActionsCol || isSelectCol || !href) {
                  return (
                    <TableCell
                      key={cell.id}
                      className={cellClassName}
                      style={columnMeta?.cellStyle}
                    >
                      {isActionsCol ? (
                        <div className="flex justify-end">{content}</div>
                      ) : (
                        content
                      )}
                    </TableCell>
                  )
                }

                // For regular cells with href, wrap content in Link
                return (
                  <TableCell
                    key={cell.id}
                    className={cellClassName}
                    style={columnMeta?.cellStyle}
                  >
                    <Link
                      href={href}
                      prefetch={false}
                      className={cn(
                        "-mx-3 -my-2 block px-3 py-2",
                        cellIndex === 0 && "-ml-[18px] pl-[18px]"
                      )}
                    >
                      {content}
                    </Link>
                  </TableCell>
                )
              })}
            </TableRow>
          </RowMenuTarget>
        )
      })}
    </>
  )
}
