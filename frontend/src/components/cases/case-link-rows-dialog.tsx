"use client"

import { type ReactNode, useCallback, useMemo, useState } from "react"
import type { TableRowRead } from "@/client"
import { Spinner } from "@/components/loading/spinner"
import { AgGridPagination } from "@/components/tables/ag-grid-pagination"
import type { TableRowQuery } from "@/components/tables/table-row-query-context"
import { TableRowsGrid } from "@/components/tables/table-rows-grid"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  nonDismissableDialogProps,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { toast } from "@/components/ui/use-toast"
import { useTablesPagination } from "@/hooks/pagination/use-tables-pagination"
import { CaseRowsLinkError, useLinkCaseRows } from "@/hooks/use-case-rows"
import {
  toRowSearchParams,
  useRowSearch,
  useShownRowSearch,
  useStaleRowQueryReset,
} from "@/hooks/use-row-search"
import { getApiErrorDetail } from "@/lib/errors"
import { useGetTable, useListTables } from "@/lib/hooks"

const DEFAULT_PAGE_SIZE = 20
const EMPTY_SELECTION: ReadonlySet<string> = new Set()
const EMPTY_ROWS: readonly TableRowRead[] = []

/** Props for {@link CaseLinkRowsDialog}. */
export interface CaseLinkRowsDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  caseId: string
  workspaceId: string
  /** Table preselected on open; falls back to the first table by name. */
  initialTableId?: string
}

/**
 * Picks rows to link to a case: choose a table, page through its rows, tick
 * the ones to link. Column headers sort and filter the whole table through
 * the API; ticked rows stay ticked throughout. Closes only through the close
 * button and Escape.
 */
export function CaseLinkRowsDialog({
  open,
  onOpenChange,
  caseId,
  workspaceId,
  initialTableId,
}: CaseLinkRowsDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        {...nonDismissableDialogProps}
        title="Link rows"
        className="flex h-[min(92dvh,960px)] w-[min(96vw,1440px)] max-w-none flex-col gap-0 overflow-hidden p-0"
      >
        {/* Radix unmounts the body on close, so every pick resets for free. */}
        <CaseLinkRowsDialogBody
          caseId={caseId}
          workspaceId={workspaceId}
          initialTableId={initialTableId}
          onOpenChange={onOpenChange}
        />
      </DialogContent>
    </Dialog>
  )
}

interface CaseLinkRowsDialogBodyProps {
  caseId: string
  workspaceId: string
  initialTableId?: string
  onOpenChange: (open: boolean) => void
}

function CaseLinkRowsDialogBody({
  caseId,
  workspaceId,
  initialTableId,
  onOpenChange,
}: CaseLinkRowsDialogBodyProps) {
  const { tables, tablesIsLoading, tablesError } = useListTables({
    workspaceId,
  })
  const sortedTables = useMemo(
    () => [...(tables ?? [])].sort((a, b) => a.name.localeCompare(b.name)),
    [tables]
  )

  const [pickedTableId, setPickedTableId] = useState(initialTableId)
  const tableId = pickedTableId ?? sortedTables[0]?.id ?? ""
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE)
  // Picks are kept per table so switching tables never drops a selection.
  const [stagedByTable, setStagedByTable] = useState<
    ReadonlyMap<string, ReadonlySet<string>>
  >(() => new Map())

  const { table, tableIsLoading, tableError } = useGetTable(
    { tableId, workspaceId },
    { enabled: Boolean(tableId) }
  )
  const { search, setSearch, debouncedSearch, clearSearch } = useRowSearch()
  const { searchTerm, searchColumn } = toRowSearchParams(debouncedSearch)
  const {
    data: pageRows,
    isLoading: rowsIsLoading,
    isPlaceholderData: rowsArePlaceholder,
    error: rowsError,
    goToNextPage,
    goToPreviousPage,
    goToFirstPage,
    hasNextPage,
    hasPreviousPage,
    currentPage,
    totalEstimate,
    startItem,
    endItem,
    sortingState,
    setSorting,
  } = useTablesPagination({
    tableId,
    workspaceId,
    limit: pageSize,
    enabled: Boolean(tableId),
    searchTerm,
    searchColumn,
  })
  const gridRows = pageRows.length > 0 ? pageRows : EMPTY_ROWS
  const isSearching = searchTerm !== null
  const appliedFilter = useShownRowSearch(debouncedSearch, rowsArePlaceholder)

  const resetRowQuery = useCallback(() => {
    setSorting("", false)
    clearSearch()
  }, [setSorting, clearSearch])
  const isStaleRowQuery = useStaleRowQueryReset({
    error: rowsError,
    isActive: isSearching || sortingState.orderBy !== null,
    reset: resetRowQuery,
  })
  const rowQuery = useMemo<TableRowQuery>(
    () => ({
      sort: sortingState,
      onSortChange: setSorting,
      filter: search,
      appliedFilter,
      onFilterChange: (filter) => {
        if (filter) {
          setSearch(filter)
        } else {
          clearSearch()
        }
      },
    }),
    [sortingState, setSorting, search, appliedFilter, setSearch, clearSearch]
  )

  // A sort or filter names a column of the table being left.
  function handleTableChange(nextTableId: string) {
    setPickedTableId(nextTableId)
    resetRowQuery()
  }

  const { linkCaseRows, linkCaseRowsIsPending } = useLinkCaseRows({
    caseId,
    workspaceId,
  })

  const staged = stagedByTable.get(tableId) ?? EMPTY_SELECTION
  let totalStaged = 0
  let stagedTableCount = 0
  for (const rowIds of stagedByTable.values()) {
    if (rowIds.size === 0) continue
    totalStaged += rowIds.size
    stagedTableCount += 1
  }

  const handleStagedChange = useCallback(
    (rowIds: string[]) => {
      setStagedByTable((previous) => {
        const next = new Map(previous)
        if (rowIds.length === 0) {
          next.delete(tableId)
        } else {
          next.set(tableId, new Set(rowIds))
        }
        return next
      })
    },
    [tableId]
  )

  function handlePageSizeChange(size: number) {
    setPageSize(size)
    goToFirstPage()
  }

  function handleClear() {
    setStagedByTable(new Map())
  }

  async function handleLink() {
    let linkedCount = 0
    let alreadyLinkedCount = 0
    // Every request commits on its own, so a failure part-way through has to
    // report what landed and unstage it before the user retries.
    const committedTableIds = new Set<string>()
    let pendingTableId: string | null = null
    try {
      for (const [stagedTableId, rowIds] of stagedByTable) {
        if (rowIds.size === 0) continue
        pendingTableId = stagedTableId
        const result = await linkCaseRows({
          tableId: stagedTableId,
          rowIds: [...rowIds],
        })
        linkedCount += result.linkedCount
        alreadyLinkedCount += result.alreadyLinkedCount
        committedTableIds.add(stagedTableId)
        pendingTableId = null
      }
    } catch (error) {
      if (error instanceof CaseRowsLinkError) {
        linkedCount += error.linkedCount
        alreadyLinkedCount += error.alreadyLinkedCount
        const committedRowIds = new Set(error.committedRowIds)
        const failedTableId = pendingTableId
        setStagedByTable((previous) =>
          dropCommitted(
            previous,
            committedTableIds,
            failedTableId,
            committedRowIds
          )
        )
        const detail = getApiErrorDetail(error.cause) ?? "Try again."
        if (linkedCount + alreadyLinkedCount > 0) {
          toast({
            title: "Some rows were not linked",
            description: `${describePartialLink(linkedCount, alreadyLinkedCount)} ${detail}`,
            variant: "destructive",
          })
          return
        }
        toast({
          title: "Could not link rows",
          description: detail,
          variant: "destructive",
        })
        return
      }
      toast({
        title: "Could not link rows",
        description: getApiErrorDetail(error) ?? "Try again.",
        variant: "destructive",
      })
      return
    }
    toast({
      title: "Rows linked",
      description: describeLinkResult(linkedCount, alreadyLinkedCount),
    })
    onOpenChange(false)
  }

  let gridContent: ReactNode
  if (tablesError) {
    gridContent = <GridMessage tone="error">Failed to load tables.</GridMessage>
  } else if (!tablesIsLoading && sortedTables.length === 0) {
    gridContent = <GridMessage>No tables in this workspace</GridMessage>
  } else if (tableError || (rowsError && !isStaleRowQuery)) {
    gridContent = (
      <GridMessage tone="error">
        Failed to load table rows.
        {(isSearching || sortingState.orderBy !== null) && (
          // The header that holds the filter is unmounted with the grid.
          <Button
            variant="outline"
            size="sm"
            className="ml-3 h-7 text-xs text-foreground"
            onClick={resetRowQuery}
          >
            Clear filter and sort
          </Button>
        )}
      </GridMessage>
    )
  } else if (tableIsLoading || !table) {
    gridContent = (
      <div className="flex h-full items-center justify-center">
        <Spinner className="size-5" />
      </div>
    )
  } else {
    gridContent = (
      <TableRowsGrid
        key={tableId}
        columns={table.columns}
        rows={gridRows}
        tableId={tableId}
        isLoading={rowsIsLoading}
        isPlaceholderData={rowsArePlaceholder}
        selectable
        selectedRowIds={staged}
        onSelectedRowIdsChange={handleStagedChange}
        widthScope="case-link-rows"
        rowQuery={rowQuery}
      />
    )
  }

  let summary = `${totalStaged} selected`
  if (stagedTableCount > 1) {
    summary += ` across ${stagedTableCount} tables`
  }

  let linkLabel = "Link rows"
  if (totalStaged === 1) {
    linkLabel = "Link 1 row"
  } else if (totalStaged > 1) {
    linkLabel = `Link ${totalStaged} rows`
  }

  return (
    <>
      <div className="flex flex-col gap-3 px-6 pt-6 pb-4 pr-10">
        <div className="flex flex-col gap-1.5">
          <DialogTitle>Link rows</DialogTitle>
          <DialogDescription>
            Select rows to link to this case.
          </DialogDescription>
        </div>
        <Select
          value={tableId}
          onValueChange={handleTableChange}
          disabled={tablesIsLoading || sortedTables.length === 0}
        >
          <SelectTrigger className="h-8 w-[280px]" aria-label="Table">
            <SelectValue placeholder="Select a table" />
          </SelectTrigger>
          <SelectContent>
            {sortedTables.map((option) => (
              <SelectItem key={option.id} value={option.id}>
                {option.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="min-h-0 flex-1 border-y">{gridContent}</div>
      <div className="px-6 py-2">
        <AgGridPagination
          currentPage={currentPage}
          hasNextPage={hasNextPage}
          hasPreviousPage={hasPreviousPage}
          pageSize={pageSize}
          // The total counts the whole table, so it is wrong under a filter.
          totalEstimate={isSearching ? undefined : totalEstimate}
          startItem={startItem}
          endItem={endItem}
          onNextPage={goToNextPage}
          onPreviousPage={goToPreviousPage}
          onFirstPage={goToFirstPage}
          onPageSizeChange={handlePageSizeChange}
          // The placeholder rows' cursors belong to the previous request.
          isLoading={rowsIsLoading || rowsArePlaceholder}
        />
      </div>
      <div className="flex items-center justify-between border-t px-6 py-4">
        <p className="text-sm text-muted-foreground tabular-nums">{summary}</p>
        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            onClick={handleClear}
            disabled={totalStaged === 0 || linkCaseRowsIsPending}
          >
            Clear
          </Button>
          <Button
            onClick={handleLink}
            disabled={totalStaged === 0 || linkCaseRowsIsPending}
          >
            {linkCaseRowsIsPending ? (
              <span className="flex items-center gap-2">
                <Spinner className="size-4" />
                Linking…
              </span>
            ) : (
              linkLabel
            )}
          </Button>
        </div>
      </div>
    </>
  )
}

/**
 * Staged picks minus everything a failed multi-request link already committed,
 * so a retry only re-sends what is left.
 */
function dropCommitted(
  staged: ReadonlyMap<string, ReadonlySet<string>>,
  committedTableIds: ReadonlySet<string>,
  failedTableId: string | null,
  committedRowIds: ReadonlySet<string>
): ReadonlyMap<string, ReadonlySet<string>> {
  const next = new Map<string, ReadonlySet<string>>()
  for (const [tableId, rowIds] of staged) {
    if (committedTableIds.has(tableId)) continue
    let remaining = rowIds
    if (tableId === failedTableId) {
      remaining = new Set(
        [...rowIds].filter((rowId) => !committedRowIds.has(rowId))
      )
    }
    if (remaining.size === 0) continue
    next.set(tableId, remaining)
  }
  return next
}

function describePartialLink(
  linkedCount: number,
  alreadyLinkedCount: number
): string {
  const linkedNoun = linkedCount === 1 ? "row" : "rows"
  let description = `Linked ${linkedCount} ${linkedNoun}`
  if (alreadyLinkedCount > 0) {
    description += ` (${alreadyLinkedCount} already linked)`
  }
  return `${description} before a request failed.`
}

function describeLinkResult(
  linkedCount: number,
  alreadyLinkedCount: number
): string {
  const linkedNoun = linkedCount === 1 ? "row" : "rows"
  let description = `Linked ${linkedCount} ${linkedNoun} to this case.`
  if (alreadyLinkedCount === 1) {
    description += " 1 was already linked."
  } else if (alreadyLinkedCount > 1) {
    description += ` ${alreadyLinkedCount} were already linked.`
  }
  return description
}

interface GridMessageProps {
  tone?: "muted" | "error"
  children: ReactNode
}

function GridMessage({ tone = "muted", children }: GridMessageProps) {
  return (
    <div className="flex h-full items-center justify-center p-6">
      <p
        className={
          tone === "error"
            ? "text-sm text-destructive"
            : "text-sm text-muted-foreground"
        }
      >
        {children}
      </p>
    </div>
  )
}
