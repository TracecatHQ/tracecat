"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import type { Row, Table } from "@tanstack/react-table"
import { Trash2Icon } from "lucide-react"
import { useState } from "react"
import { DataTableViewOptions } from "@/components/data-table"
import { DataTableFacetedFilter } from "@/components/data-table/faceted-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import { Spinner } from "@/components/loading/spinner"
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
}

export function DataTableToolbar<TData>({
  filterProps,
  fields,
  table,
  onDeleteRows,
  actions,
}: InternalDataTableToolbarProps<TData>) {
  const isFiltered = table.getState().columnFilters.length > 0
  const hasSelection = Object.keys(table.getState().rowSelection).length > 0
  const [isDeleting, setIsDeleting] = useState(false)
  const rawSearchValue = filterProps
    ? table.getColumn(filterProps.column)?.getFilterValue()
    : undefined
  const searchValue = typeof rawSearchValue === "string" ? rawSearchValue : ""
  return (
    <header className="flex h-10 shrink-0 items-center gap-3 border-b pl-3 pr-4">
      <div className="flex min-w-0 flex-1 items-center gap-2">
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
        ) : (
          <div className="flex-1" />
        )}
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
      </div>
      <div className="ml-auto flex shrink-0 items-center gap-2">
        <DataTableViewOptions table={table} />
        {actions}
      </div>
    </header>
  )
}
