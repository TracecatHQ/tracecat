"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import type { Row, Table } from "@tanstack/react-table"
import { ListFilterIcon, Trash2Icon } from "lucide-react"
import { useState } from "react"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { DataTableViewOptions } from "@/components/data-table"
import {
  type DataTableItemLabel,
  DataTableLimitSelect,
  DataTablePageControls,
  type ServerSidePaginationProps,
} from "@/components/data-table/pagination"
import {
  parseTableMultiFilterValue,
  toTableMultiFilterValue,
} from "@/components/filters/multi-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import { Spinner } from "@/components/loading/spinner"
import {
  ListSelectionCheckbox,
  PageFilterBar,
  PageToolbar,
} from "@/components/page-toolbar"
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

/** Controls and item labels for a data table toolbar. */
export interface DataTableToolbarProps<TData> {
  itemLabel?: DataTableItemLabel
  filterProps?: DataTableToolbarFilterProps
  fields?: DataTableToolbarField[]
  onDeleteRows?: (selectedRows: Row<TData>[]) => Promise<void> | void
  actions?: React.ReactNode
  selectAllLabel?: string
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
  selectAllLabel,
  paginate = true,
  itemLabel,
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
  const selectAll = selectAllLabel ? (
    table.getRowModel().rows.length > 0 ? (
      <ListSelectionCheckbox
        aria-label={selectAllLabel}
        checked={
          table.getIsAllPageRowsSelected() ||
          (table.getIsSomePageRowsSelected() ? "indeterminate" : false)
        }
        onCheckedChange={(checked) =>
          table.toggleAllPageRowsSelected(checked === true)
        }
      />
    ) : (
      <ListSelectionCheckbox />
    )
  ) : null
  const showFilterBar = hasFields || canDeleteSelection || Boolean(selectAll)

  const filterProperties: CaseFilterProperty[] = (fields ?? []).map((field) => {
    const column = table.getColumn(field.column)
    const state = parseTableMultiFilterValue(column?.getFilterValue())
    return {
      kind: "multi",
      key: field.column,
      label: field.title ?? field.column,
      icon: <ListFilterIcon className="size-3.5 text-muted-foreground" />,
      options: field.options,
      value: state.values,
      onChange: (values) =>
        column?.setFilterValue(
          toTableMultiFilterValue({ values, mode: state.mode })
        ),
    }
  })

  const hasFilterChips = (fields ?? []).some(
    (field) =>
      parseTableMultiFilterValue(
        table.getColumn(field.column)?.getFilterValue()
      ).values.length > 0
  )

  return (
    <>
      <PageToolbar
        actions={
          <>
            {actions}
            <DataTableViewOptions table={table} />
            <DataTablePageControls
              table={table}
              showSelectedRows={showSelectedRows}
              serverSide={serverSidePagination}
              paginate={paginate}
              itemLabel={itemLabel}
            />
            {paginate ? (
              <DataTableLimitSelect
                table={table}
                serverSide={serverSidePagination}
              />
            ) : null}
          </>
        }
      >
        {!showFilterBar && selectAll}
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
          selection={{ selectAll }}
          className="flex-nowrap items-start"
          trailing={
            isFiltered ? (
              <Button
                variant="ghost"
                onClick={() => table.resetColumnFilters()}
                className="h-6 px-2 text-xs text-muted-foreground"
              >
                Reset
                <Cross2Icon className="ml-1.5 size-3" />
              </Button>
            ) : undefined
          }
        >
          <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <legend className="sr-only">Table filters</legend>
            {fields?.map((field) => {
              const column = table.getColumn(field.column)
              const state = parseTableMultiFilterValue(column?.getFilterValue())
              if (state.values.length === 0) {
                return null
              }
              return (
                <CaseMultiFilterChip
                  key={field.column}
                  label={field.title ?? field.column}
                  noun={(field.title ?? field.column).toLowerCase()}
                  icon={
                    <ListFilterIcon className="size-3.5 text-muted-foreground" />
                  }
                  options={field.options}
                  value={state.values}
                  onChange={(values) =>
                    column?.setFilterValue(
                      toTableMultiFilterValue({ values, mode: state.mode })
                    )
                  }
                  mode={state.mode}
                  onModeChange={(mode) =>
                    column?.setFilterValue(
                      toTableMultiFilterValue({ values: state.values, mode })
                    )
                  }
                />
              )
            })}
            {hasFields ? (
              <CaseAddFilterMenu
                properties={filterProperties}
                showLabel={!hasFilterChips}
              />
            ) : null}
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
          </fieldset>
        </PageFilterBar>
      ) : null}
    </>
  )
}
