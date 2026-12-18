"use client"

import type { RowClassRules } from "ag-grid-community"
import {
  ChevronLeft,
  ChevronRight,
  Link2,
  Maximize2,
  PanelLeftOpen,
  Pencil,
  Plus,
  Unlink2,
} from "lucide-react"
import {
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
  useCallback,
  useMemo,
  useState,
} from "react"
import type { TableColumnRead, TableRowRead } from "@/client"
import { CaseEditRowDialog } from "@/components/cases/case-edit-row-dialog"
import { CaseInsertRowDialog } from "@/components/cases/case-insert-row-dialog"
import { buildRelatedCasesColumnDef } from "@/components/cases/case-related-cases-cell"
import { TASK_ICON_TRIGGER_CLASS } from "@/components/cases/case-task-fields"
import { BulkActionsPalette } from "@/components/command-palette/bulk-actions-palette"
import { ListSelectionCheckbox } from "@/components/page-toolbar"
import { AgGridPagination } from "@/components/tables/ag-grid-pagination"
import {
  GRID_ROW_ACTIONS_COLUMN,
  GridRowMenuProvider,
} from "@/components/tables/ag-grid-row-actions"
import { TableCellValueDialog } from "@/components/tables/table-cell-value-dialog"
import {
  TablePanelProvider,
  useTablePanel,
} from "@/components/tables/table-panel-context"
import type { TableRowQuery } from "@/components/tables/table-row-query-context"
import {
  type TableRowCellChange,
  TableRowsGrid,
} from "@/components/tables/table-rows-grid"
import { Button } from "@/components/ui/button"
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuTrigger,
} from "@/components/ui/context-menu"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  RowMenuContextItems,
  RowMenuItem,
  RowMenuSeparator,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useCaseRowsPagination } from "@/hooks/pagination/use-case-rows-pagination"
import {
  CaseRowsUnlinkError,
  useUnlinkCaseRows,
  useUpdateCaseRow,
} from "@/hooks/use-case-rows"
import {
  toRowSearchParams,
  useRowSearch,
  useShownRowSearch,
  useStaleRowQueryReset,
} from "@/hooks/use-row-search"
import {
  isAvailableRow,
  toGridRow,
  UNAVAILABLE_ROW_CLASS_RULES,
} from "@/lib/cases/case-rows"
import { getApiErrorDetail } from "@/lib/errors"
import { cn } from "@/lib/utils"

/**
 * Rows per page inline, fixed: the case view pages with two header arrows, not
 * a bar. The expanded dialog starts from the same size and lets it change.
 */
export const CASE_LINKED_TABLE_PAGE_SIZE = 20
const EMPTY_SELECTION: ReadonlySet<string> = new Set()
const EMPTY_ROWS: readonly TableRowRead[] = []

/** The quiet ghost button every table header action shares. */
const HEADER_ACTION_CLASS = "h-7 px-2 text-xs text-muted-foreground"

/**
 * A header page arrow: the panel's shared 24px icon trigger, muted until
 * hovered and faded out at the ends of the range.
 */
const PAGE_ARROW_CLASS = cn(
  TASK_ICON_TRIGGER_CLASS,
  "text-muted-foreground hover:text-foreground disabled:pointer-events-none disabled:opacity-40"
)

/** Props for {@link CaseLinkedTable}. */
export interface CaseLinkedTableProps {
  caseId: string
  workspaceId: string
  tableId: string
  tableName: string | null
  rowCount: number
  /** Table schema from the case-scoped summary, not a `table:read`. */
  columns: readonly TableColumnRead[]
  /** Whether the viewer holds `case:update`; gates row selection and unlink. */
  canUpdate: boolean
  /**
   * Whether the viewer holds both `case:update` and `table:read`; gates the
   * link button, since the link dialog reads tables.
   */
  canLink: boolean
  /**
   * Whether the viewer holds both `case:update` and `table:create`; gates the
   * add button, which inserts a new row and links it.
   */
  canAddRow: boolean
  /** Whether the viewer holds `table:update`; gates editing cells. */
  canEditCells: boolean
  onLinkRows: () => void
  /**
   * Opens a row's profile, on a row click or from its context menu. The
   * expanded dialog closes itself first: the profile drawer sits outside it,
   * where the modal dialog would leave it inert.
   */
  onOpenRowProfile?: (rowId: string) => void
  /** The row whose profile is open, highlighted in the grid. */
  activeRowId?: string | null
  /**
   * `inline` is the table as it sits in the case's Tables panel. `expanded` is
   * the same table filling a dialog: its grid takes the height it is given,
   * and a pagination bar replaces the header arrows.
   */
  variant?: "inline" | "expanded"
}

/**
 * One linked table: a header line and its grid. The header carries the table's
 * name and row count on the left, and on the right the selection's unlink
 * control, the link button, the add button, the expand button, and — only once
 * the rows outrun a single page — two borderless arrows. Paging is read-only,
 * so the arrows ignore the scopes; the count text becomes the visible range
 * once a paged request lands, standing in for the page number the arrows
 * deliberately drop.
 *
 * Column headers sort and filter the table's linked rows through the API, so
 * both reach every page. While either is on, links whose row was deleted are
 * left out, and the header keeps counting every linked row.
 *
 * The expand button opens the same component as its `expanded` variant in a
 * dialog. The two are separate instances, each with its own page and its own
 * selection; they agree through the query cache, which every mutation here
 * invalidates.
 *
 * Cells are edited in place. The grid holds an edit locally while it saves, so
 * once the save settles the rows are rebuilt from the refetched links: a
 * rejected edit falls back to the server's value instead of lingering.
 */
export function CaseLinkedTable({
  caseId,
  workspaceId,
  tableId,
  tableName,
  rowCount,
  columns,
  canUpdate,
  canLink,
  canAddRow,
  canEditCells,
  onLinkRows,
  onOpenRowProfile,
  activeRowId = null,
  variant = "inline",
}: CaseLinkedTableProps) {
  const isExpanded = variant === "expanded"
  const [menuRow, setMenuRow] = useState<TableRowRead | null>(null)
  const [editRow, setEditRow] = useState<TableRowRead | null>(null)
  const [selectedRowIds, setSelectedRowIds] =
    useState<ReadonlySet<string>>(EMPTY_SELECTION)
  const [insertDialogOpen, setInsertDialogOpen] = useState(false)
  const [expandedOpen, setExpandedOpen] = useState(false)
  const [pageSize, setPageSize] = useState(CASE_LINKED_TABLE_PAGE_SIZE)
  // Bumped after every save so the grid's rows are rebuilt from the cache.
  const [rowsRevision, setRowsRevision] = useState(0)

  const { search, setSearch, debouncedSearch, clearSearch } = useRowSearch()
  const { searchTerm, searchColumn } = toRowSearchParams(debouncedSearch)
  const {
    data: caseRows,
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
  } = useCaseRowsPagination({
    caseId,
    tableId,
    workspaceId,
    limit: pageSize,
    searchTerm,
    searchColumn,
  })
  const isSearching = searchTerm !== null
  const appliedFilter = useShownRowSearch(debouncedSearch, rowsArePlaceholder)
  // The placeholder rows' cursors belong to the previous request.
  const pagingIsBlocked = rowsIsLoading || rowsArePlaceholder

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
  const { unlinkCaseRows, unlinkCaseRowsIsPending } = useUnlinkCaseRows({
    caseId,
    workspaceId,
  })
  const { updateCaseRow } = useUpdateCaseRow({ caseId, workspaceId })

  // A refetch that changes nothing hands back the same links, so `caseRows`
  // alone would leave the grid showing an edit the server refused; the
  // revision forces fresh row objects, which the grid takes as the truth.
  const rows = useMemo<readonly TableRowRead[]>(
    () => (caseRows.length > 0 ? caseRows.map(toGridRow) : EMPTY_ROWS),
    [caseRows, rowsRevision]
  )
  const selectedCount = selectedRowIds.size
  const allVisibleSelected =
    rows.length > 0 && rows.every((row) => selectedRowIds.has(row.id))
  // One page of rows needs no arrows and no range: the count says it all.
  const isPaged = hasPreviousPage || hasNextPage
  // Stepping to a page reports the new page's bounds before its rows arrive, so
  // an in-flight or failed page would read backwards ("21–20 of 0"): fall back
  // to the summary count until the page has rows to describe.
  const showRange =
    isPaged &&
    !pagingIsBlocked &&
    !rowsError &&
    caseRows.length > 0 &&
    endItem >= startItem &&
    // The total counts every linked row, so a filtered range would mislead.
    !isSearching
  // A missing or zero estimate is the empty page talking, not a real total.
  const totalRows =
    totalEstimate && totalEstimate > 0 ? totalEstimate : rowCount

  function handleExpand() {
    // The dialog keeps its own selection, and can unlink rows ticked here.
    setSelectedRowIds(EMPTY_SELECTION)
    setExpandedOpen(true)
  }

  function handlePageSizeChange(size: number) {
    setPageSize(size)
    goToFirstPage()
  }

  async function handleUnlink() {
    const rowIds = [...selectedRowIds]
    if (rowIds.length === 0) return
    try {
      const { unlinkedCount } = await unlinkCaseRows({ tableId, rowIds })
      setSelectedRowIds(EMPTY_SELECTION)
      goToFirstPage()
      toast({
        title: "Rows unlinked",
        description: `Unlinked ${unlinkedCount} ${
          unlinkedCount === 1 ? "row" : "rows"
        } from this case.`,
      })
    } catch (error) {
      // Every request commits on its own: deselect what landed before a retry.
      if (error instanceof CaseRowsUnlinkError) {
        const committedRowIds = new Set(error.committedRowIds)
        setSelectedRowIds((previous) =>
          dropCommitted(previous, committedRowIds)
        )
        goToFirstPage()
        const detail = getApiErrorDetail(error.cause) ?? "Try again."
        if (error.unlinkedCount > 0) {
          toast({
            title: "Some rows were not unlinked",
            description: `Unlinked ${error.unlinkedCount} ${
              error.unlinkedCount === 1 ? "row" : "rows"
            } before a request failed. ${detail}`,
            variant: "destructive",
          })
          return
        }
        toast({
          title: "Could not unlink rows",
          description: detail,
          variant: "destructive",
        })
        return
      }
      toast({
        title: "Could not unlink rows",
        description: getApiErrorDetail(error) ?? "Try again.",
        variant: "destructive",
      })
    }
  }

  const hasRowActions = Boolean(onOpenRowProfile || canEditCells || canUpdate)
  const pinnedColumnDefs = useMemo(
    () => [
      buildRelatedCasesColumnDef({ caseId, workspaceId, tableId }),
      ...(hasRowActions ? [GRID_ROW_ACTIONS_COLUMN] : []),
    ],
    [caseId, workspaceId, tableId, hasRowActions]
  )

  const rowClassRules = useMemo<RowClassRules<TableRowRead>>(
    () => ({
      ...UNAVAILABLE_ROW_CLASS_RULES,
      "!bg-muted/60": (params) =>
        activeRowId !== null && params.data?.id === activeRowId,
    }),
    [activeRowId]
  )

  async function handleUnlinkRow(row: TableRowRead) {
    try {
      await unlinkCaseRows({ tableId, rowIds: [row.id] })
      setSelectedRowIds((previous) =>
        dropCommitted(previous, new Set([row.id]))
      )
      goToFirstPage()
      toast({
        title: "Row unlinked",
        description: "Unlinked the row from this case.",
      })
    } catch (error) {
      const cause = error instanceof CaseRowsUnlinkError ? error.cause : error
      toast({
        title: "Could not unlink row",
        description: getApiErrorDetail(cause) ?? "Try again.",
        variant: "destructive",
      })
    }
  }

  /**
   * Picks the row under the pointer for the context menu. Anywhere that is
   * not a row, or a cell being edited, keeps the browser's own menu.
   */
  function rowAtEvent(target: EventTarget | null): TableRowRead | null {
    if (!(target instanceof Element)) return null
    if (target.closest(".ag-cell-inline-editing, .ag-popup-editor")) return null
    const rowId = target.closest(".ag-row")?.getAttribute("row-id")
    if (!rowId) return null
    return rows.find((row) => row.id === rowId) ?? null
  }

  function handleGridPointerDown(event: PointerEvent<HTMLDivElement>) {
    if (event.button === 2 || event.ctrlKey) {
      setMenuRow(rowAtEvent(event.target))
    }
  }

  function handleGridContextMenu(event: MouseEvent<HTMLDivElement>) {
    const row = rowAtEvent(event.target)
    if (!row) {
      // Stops the menu opening empty; Radix skips a prevented event.
      event.preventDefault()
      return
    }
    setMenuRow(row)
  }

  function renderRowItems(row: TableRowRead) {
    return (
      <>
        {onOpenRowProfile && (
          <RowMenuItem onSelect={() => onOpenRowProfile(row.id)}>
            <PanelLeftOpen className="mr-2 size-3.5" />
            Open profile
          </RowMenuItem>
        )}
        {canEditCells && (
          <RowMenuItem
            disabled={!isAvailableRow(row)}
            onSelect={() => setEditRow(row)}
          >
            <Pencil className="mr-2 size-3.5" />
            Edit row
          </RowMenuItem>
        )}
        {canUpdate && (
          <>
            {(onOpenRowProfile || canEditCells) && <RowMenuSeparator />}
            <RowMenuItem
              className="text-red-600 focus:text-red-600 dark:text-red-400 dark:focus:text-red-400"
              disabled={unlinkCaseRowsIsPending}
              onSelect={() => handleUnlinkRow(row)}
            >
              <Unlink2 className="mr-2 size-3.5" />
              Unlink row
            </RowMenuItem>
          </>
        )}
      </>
    )
  }

  async function handleCellValueChange({
    rowId,
    column,
    value,
  }: TableRowCellChange) {
    try {
      await updateCaseRow({ tableId, rowId, data: { [column]: value } })
    } catch {
      // The update hook already toasted; the rebuild below drops the edit.
    }
    setRowsRevision((revision) => revision + 1)
  }

  let gridContent: ReactNode
  if (rowsError && !isStaleRowQuery) {
    gridContent = (
      <div className="flex items-center gap-3 p-3 text-sm text-destructive">
        Failed to load linked rows.
        {(isSearching || sortingState.orderBy !== null) && (
          // The header that holds the filter is unmounted with the grid.
          <Button
            variant="outline"
            size="sm"
            className="h-7 text-xs text-foreground"
            onClick={resetRowQuery}
          >
            Clear filter and sort
          </Button>
        )}
      </div>
    )
  } else {
    gridContent = (
      <GridRowMenuProvider value={renderRowItems}>
        {/* Non-modal: a modal menu closing alongside the expanded dialog can
            leave `pointer-events: none` stuck on the body. */}
        <ContextMenu modal={false}>
          <ContextMenuTrigger
            asChild
            disabled={!hasRowActions || menuRow === null}
            onContextMenu={handleGridContextMenu}
          >
            <div
              className={cn(
                isExpanded && "h-full",
                onOpenRowProfile && "[&_.ag-row]:cursor-pointer"
              )}
              onPointerDownCapture={handleGridPointerDown}
            >
              <TableRowsGrid
                columns={columns}
                rows={rows}
                tableId={tableId}
                isLoading={rowsIsLoading}
                isPlaceholderData={rowsArePlaceholder}
                selectable={canUpdate}
                toolbarSelection
                selectedRowIds={selectedRowIds}
                onSelectedRowIdsChange={(ids) =>
                  setSelectedRowIds(new Set(ids))
                }
                autoHeight={!isExpanded}
                rowClassRules={rowClassRules}
                widthScope="case-rows"
                cellPanel
                onCellValueChange={
                  canEditCells ? handleCellValueChange : undefined
                }
                isRowEditable={isAvailableRow}
                sizeColumnsToContent
                rowQuery={rowQuery}
                pinnedColumnDefs={pinnedColumnDefs}
                onRowClicked={
                  onOpenRowProfile
                    ? (row) => onOpenRowProfile(row.id)
                    : undefined
                }
              />
            </div>
          </ContextMenuTrigger>
          {hasRowActions && menuRow && (
            <ContextMenuContent className="w-48">
              <RowMenuContextItems>
                {renderRowItems(menuRow)}
              </RowMenuContextItems>
            </ContextMenuContent>
          )}
        </ContextMenu>
      </GridRowMenuProvider>
    )
  }

  const header = (
    <div
      className={cn(
        "flex items-center justify-between gap-4",
        // The dialog's close button sits in its top-right corner.
        isExpanded ? "px-6 pb-4 pr-14 pt-5" : "px-1 py-1.5"
      )}
    >
      <div className="flex min-w-0 items-center gap-2">
        {canUpdate && rows.length > 0 && (
          <ListSelectionCheckbox
            aria-label="Select all visible linked rows"
            disabled={pagingIsBlocked || unlinkCaseRowsIsPending}
            checked={
              allVisibleSelected ||
              (rows.some((row) => selectedRowIds.has(row.id))
                ? "indeterminate"
                : false)
            }
            onCheckedChange={(checked) => {
              setSelectedRowIds((previous) => {
                const next = new Set(previous)
                for (const row of rows) {
                  if (checked) next.add(row.id)
                  else next.delete(row.id)
                }
                return next
              })
            }}
          />
        )}
        <div className="flex min-w-0 items-baseline gap-2">
          <span className="truncate text-sm font-medium">
            {tableName ?? "Table"}
          </span>
          {showRange ? (
            <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
              {startItem}–{endItem} of {totalRows}
            </span>
          ) : (
            <span className="shrink-0 text-xs text-muted-foreground">
              {rowCount} {rowCount === 1 ? "row" : "rows"}
            </span>
          )}
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-1">
        {canUpdate && (
          <BulkActionsPalette
            count={selectedCount}
            clear={() => setSelectedRowIds(new Set())}
            busy={unlinkCaseRowsIsPending}
            actions={[
              { label: "Unlink", destructive: true, run: handleUnlink },
            ]}
          />
        )}
        {canLink && (
          <Button
            variant="ghost"
            size="sm"
            className={HEADER_ACTION_CLASS}
            onClick={onLinkRows}
          >
            <Link2 className="mr-1 size-3" />
            Link rows
          </Button>
        )}
        {canAddRow && (
          <Button
            variant="ghost"
            size="sm"
            className={HEADER_ACTION_CLASS}
            onClick={() => setInsertDialogOpen(true)}
          >
            <Plus className="mr-1 size-3" />
            Insert row
          </Button>
        )}
        {!isExpanded && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                aria-label="Expand table"
                className="size-7 p-0 text-muted-foreground"
                onClick={handleExpand}
              >
                <Maximize2 className="size-3" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Expand table</TooltipContent>
          </Tooltip>
        )}
        {!isExpanded && isPaged && (
          <span className="flex items-center">
            <button
              type="button"
              aria-label="Previous page"
              className={PAGE_ARROW_CLASS}
              disabled={!hasPreviousPage || pagingIsBlocked}
              onClick={goToPreviousPage}
            >
              <ChevronLeft className="size-4" />
            </button>
            <button
              type="button"
              aria-label="Next page"
              className={PAGE_ARROW_CLASS}
              disabled={!hasNextPage || pagingIsBlocked}
              onClick={goToNextPage}
            >
              <ChevronRight className="size-4" />
            </button>
          </span>
        )}
      </div>
    </div>
  )

  const insertDialog = (
    <>
      {canAddRow && (
        <CaseInsertRowDialog
          open={insertDialogOpen}
          onOpenChange={setInsertDialogOpen}
          caseId={caseId}
          workspaceId={workspaceId}
          tableId={tableId}
          tableName={tableName}
          columns={columns}
        />
      )}
      {canEditCells && (
        <CaseEditRowDialog
          row={editRow}
          onOpenChange={(open) => {
            if (!open) setEditRow(null)
          }}
          caseId={caseId}
          workspaceId={workspaceId}
          tableId={tableId}
          tableName={tableName}
          columns={columns}
        />
      )}
    </>
  )

  if (isExpanded) {
    return (
      <>
        {header}
        <div className="min-h-0 flex-1 border-y">{gridContent}</div>
        <div className="px-6 py-2">
          <AgGridPagination
            currentPage={currentPage}
            hasNextPage={hasNextPage}
            hasPreviousPage={hasPreviousPage}
            pageSize={pageSize}
            totalEstimate={isSearching ? undefined : totalEstimate}
            startItem={startItem}
            endItem={endItem}
            onNextPage={goToNextPage}
            onPreviousPage={goToPreviousPage}
            onFirstPage={goToFirstPage}
            onPageSizeChange={handlePageSizeChange}
            isLoading={pagingIsBlocked}
          />
        </div>
        {insertDialog}
      </>
    )
  }

  return (
    <div className="flex flex-col gap-2">
      {header}
      <div className="overflow-hidden rounded-md border">{gridContent}</div>
      {insertDialog}
      <CaseLinkedTableDialog
        open={expandedOpen}
        onOpenChange={setExpandedOpen}
        caseId={caseId}
        workspaceId={workspaceId}
        tableId={tableId}
        tableName={tableName}
        rowCount={rowCount}
        columns={columns}
        canUpdate={canUpdate}
        canLink={canLink}
        canAddRow={canAddRow}
        canEditCells={canEditCells}
        onLinkRows={onLinkRows}
        activeRowId={activeRowId}
        onOpenRowProfile={
          onOpenRowProfile
            ? (rowId) => {
                // The page's drawer sits outside the modal dialog, inert
                // under it.
                setExpandedOpen(false)
                onOpenRowProfile(rowId)
              }
            : undefined
        }
      />
    </div>
  )
}

interface CaseLinkedTableDialogProps
  extends Omit<CaseLinkedTableProps, "variant"> {
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * A linked table at the size of the link rows dialog. It gets a cell panel of
 * its own, so a long value's dialog stacks over this one rather than opening
 * from the page behind it.
 */
function CaseLinkedTableDialog(props: CaseLinkedTableDialogProps) {
  return (
    <TablePanelProvider>
      <CaseLinkedTableDialogContent {...props} />
    </TablePanelProvider>
  )
}

function CaseLinkedTableDialogContent({
  open,
  onOpenChange,
  ...tableProps
}: CaseLinkedTableDialogProps) {
  const { closePanel } = useTablePanel()
  const title = tableProps.tableName ?? "Table"

  function handleOpenChange(nextOpen: boolean) {
    if (!nextOpen) closePanel()
    onOpenChange(nextOpen)
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        className="flex h-[min(92dvh,960px)] w-[min(96vw,1440px)] max-w-none flex-col gap-0 overflow-hidden p-0"
        onEscapeKeyDown={(event) => {
          // Radix sees Escape before the grid does: one that ends a cell edit
          // must not also close the dialog.
          const target = event.target instanceof Element ? event.target : null
          if (target?.closest(".ag-cell-inline-editing, .ag-popup-editor")) {
            event.preventDefault()
          }
        }}
      >
        <DialogTitle className="sr-only">{title}</DialogTitle>
        <DialogDescription className="sr-only">
          Rows of {title} linked to this case.
        </DialogDescription>
        {/* Radix unmounts the body on close, so the page and picks reset. */}
        <CaseLinkedTable {...tableProps} variant="expanded" />
        <TableCellValueDialog />
      </DialogContent>
    </Dialog>
  )
}

/**
 * The selection minus everything a failed multi-request unlink already
 * committed, so a retry only re-sends what is left.
 */
function dropCommitted(
  selected: ReadonlySet<string>,
  committedRowIds: ReadonlySet<string>
): ReadonlySet<string> {
  const remaining = new Set(
    [...selected].filter((rowId) => !committedRowIds.has(rowId))
  )
  return remaining.size === 0 ? EMPTY_SELECTION : remaining
}
