"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import type { Row, Table } from "@tanstack/react-table"
import { Trash2Icon } from "lucide-react"
import { useState } from "react"
import { DataTableViewOptions } from "@/components/data-table"
import { DataTableFacetedFilter } from "@/components/data-table/faceted-filter"
import {
  DataTableLimitSelect,
  DataTablePageControls,
  type ServerSidePaginationProps,
} from "@/components/data-table/pagination"
import { ListHeaderSearch } from "@/components/list-header-search"
import { Spinner } from "@/components/loading/spinner"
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
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"

export interface DataTableToolbarProps<TData> {
  filterProps?: DataTableToolbarFilterProps
  fields?: DataTableToolbarField[]
  onDeleteRows?: (selectedRows: Row<TData>[]) => Promise<void> | void
  actions?: React.ReactNode
  /**
   * Set to `false` for a short list that shows every row at once: no
   * Prev / Next pair and no page size.
   */
  paginate?: boolean
}

interface DataTableToolbarFilterProps {
  placeholder: string
  column: string
}

interface DataTableToolbarField {
  column: string
  title?: string
  options: {
    label: string
    value: string
    icon?: React.ComponentType<{ className?: string }>
  }[]
}

interface InternalDataTableToolbarProps<TData>
  extends DataTableToolbarProps<TData> {
  table: Table<TData>
  showSelectedRows?: boolean
  serverSidePagination?: ServerSidePaginationProps
}

/**
 * The two bands above a data table, laid out like the workflows and cases
 * pages: search, row count, paging and actions first, then filters and the
 * page size.
 */
export function DataTableToolbar<TData>({
  filterProps,
  fields,
  table,
  onDeleteRows,
  actions,
  paginate = true,
  showSelectedRows,
  serverSidePagination,
}: InternalDataTableToolbarProps<TData>) {
  const isFiltered = table.getState().columnFilters.length > 0
  const hasSelection = Object.keys(table.getState().rowSelection).length > 0
  const [isDeleting, setIsDeleting] = useState(false)
  const rawSearchValue = filterProps
    ? table.getColumn(filterProps.column)?.getFilterValue()
    : undefined
  const searchValue = typeof rawSearchValue === "string" ? rawSearchValue : ""
  const hasFields = fields !== undefined && fields.length > 0
  const canDeleteSelection = hasSelection && onDeleteRows !== undefined
  // The second band only exists when it has something to hold.
  const showFilterBar = paginate || hasFields || canDeleteSelection
  return (
    <>
      <PageToolbar
        actions={
          <>
            <DataTablePageControls
              table={table}
              showSelectedRows={showSelectedRows}
              serverSide={serverSidePagination}
              paginate={paginate}
            />
            <DataTableViewOptions table={table} />
            {actions}
          </>
        }
      >
        {filterProps ? (
          <ListHeaderSearch
            placeholder={filterProps.placeholder ?? "Search..."}
            value={searchValue}
            onChange={(event) =>
              table
                .getColumn(filterProps.column)
                ?.setFilterValue(event.target.value)
            }
          />
        ) : null}
      </PageToolbar>
      {showFilterBar ? (
        <PageFilterBar
          trailing={
            paginate ? (
              <DataTableLimitSelect
                table={table}
                serverSide={serverSidePagination}
              />
            ) : undefined
          }
        >
          {fields?.map((field) => (
            <DataTableFacetedFilter
              key={field.column}
              column={table.getColumn(field.column)}
              title={field.title}
              options={field.options}
            />
          ))}
          {isFiltered && (
            <Button
              variant="ghost"
              onClick={() => table.resetColumnFilters()}
              className="h-6 px-2 text-xs text-muted-foreground"
            >
              Reset
              <Cross2Icon className="ml-1.5 size-3" />
            </Button>
          )}
          {hasSelection && onDeleteRows && (
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-xs text-muted-foreground"
                >
                  <span className="flex items-center">
                    <Trash2Icon className="size-3.5" />
                    <span className="ml-1.5">Delete</span>
                  </span>
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Confirm deletion</AlertDialogTitle>
                  <AlertDialogDescription>
                    Are you sure you want to delete the selected items? This
                    action cannot be undone.
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>Cancel</AlertDialogCancel>
                  <AlertDialogAction
                    variant="destructive"
                    onClick={async () => {
                      try {
                        setIsDeleting(true)
                        const selectedRows =
                          table.getFilteredSelectedRowModel().rows
                        if (!onDeleteRows || selectedRows.length === 0) return
                        await onDeleteRows(selectedRows)
                        table.resetRowSelection()
                      } finally {
                        setIsDeleting(false)
                      }
                    }}
                    disabled={isDeleting}
                  >
                    {isDeleting ? (
                      <span className="flex items-center">
                        <Spinner className="size-4" />
                        <span className="ml-2">Deleting...</span>
                      </span>
                    ) : (
                      "Delete"
                    )}
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          )}
        </PageFilterBar>
      ) : null}
    </>
  )
}
