"use client"

import {
  ChevronDown,
  ChevronUp,
  Layers,
  LayoutListIcon,
  Table2,
} from "lucide-react"
import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import type {
  CaseLinkedTableRead,
  CaseTableRowRead,
  TableColumnRead,
} from "@/client"
import { CaseRelatedCasesList } from "@/components/cases/case-related-cases-list"
import {
  CaseValueDrawer,
  DRAWER_AUTOFOCUS_ATTRIBUTE,
} from "@/components/cases/case-value-drawer"
import { Button } from "@/components/ui/button"
import { Kbd } from "@/components/ui/kbd"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Separator } from "@/components/ui/separator"
import { Skeleton } from "@/components/ui/skeleton"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useCaseRowsPagination } from "@/hooks/pagination/use-case-rows-pagination"

type ProfileTab = "entity" | "related-cases"

function isProfileTab(value: string): value is ProfileTab {
  return value === "entity" || value === "related-cases"
}

/** Matches the action panel's tabs in the workflow builder. */
const PROFILE_TAB_TRIGGER_CLASS =
  "flex h-full min-w-24 items-center justify-center rounded-none py-0 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"

/** The linked row a profile shows; `rowId: null` picks the table's first. */
export interface CaseRowProfileTarget {
  tableId: string
  rowId: string | null
}

/** Props for {@link CaseRowProfileDrawer}. */
export interface CaseRowProfileDrawerProps {
  /** The row shown; `null` keeps the drawer closed. */
  target: CaseRowProfileTarget | null
  onTargetChange: (target: CaseRowProfileTarget) => void
  onClose: () => void
  caseId: string
  workspaceId: string
  /** The case's linked tables, for the table switcher. */
  linkedTables: readonly CaseLinkedTableRead[]
}

/**
 * Rows per page for up/down: the API's largest page, in link order. Stepping
 * past a page's edge loads the adjacent page.
 */
const PROFILE_ROWS_LIMIT = 200

/**
 * Returns `true` when an arrow key on `target` belongs to something else:
 * typing, a menu or listbox, the grid's own cell navigation, or a modal
 * dialog layered over the page. The profile's own non-modal drawer does not
 * count as one.
 */
function shouldIgnoreArrowKey(target: EventTarget | null): boolean {
  if (target instanceof HTMLElement) {
    const tagName = target.tagName
    if (
      target.isContentEditable ||
      tagName === "INPUT" ||
      tagName === "TEXTAREA" ||
      tagName === "SELECT"
    ) {
      return true
    }
    if (
      target.closest(
        "[contenteditable='true'], [role='textbox'], [role='combobox'], [role='listbox'], [role='menu'], [role='grid'], [role='treegrid'], [data-radix-popper-content-wrapper]"
      )
    ) {
      return true
    }
  }
  return Boolean(
    document.querySelector(
      "[role='dialog'][data-state='open']:not([data-case-value-drawer]), [role='alertdialog'][data-state='open'], [role='menu'][data-state='open']"
    )
  )
}

/**
 * The row's display name: its first non-empty text or number value, in
 * column order.
 */
export function getRowDisplayName(
  row: CaseTableRowRead,
  columns: readonly TableColumnRead[]
): string {
  const data = row.row_data ?? {}
  for (const column of columns) {
    const value = data[column.name]
    if (typeof value === "string" && value.trim() !== "") return value
    if (typeof value === "number") return String(value)
  }
  return `Row ${row.row_id.slice(0, 8)}`
}

function formatTimestamp(timestamp: string): string {
  const date = new Date(timestamp)
  return Number.isNaN(date.getTime()) ? timestamp : date.toLocaleString()
}

function ProfileValue({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === "") {
    return <span className="text-muted-foreground">—</span>
  }
  if (typeof value === "object") {
    return (
      <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all font-mono text-xs">
        {JSON.stringify(value, null, 2)}
      </pre>
    )
  }
  return (
    <span className="whitespace-pre-wrap break-words">{String(value)}</span>
  )
}

function ProfileSection({
  title,
  children,
}: {
  title: ReactNode
  children: ReactNode
}) {
  return (
    <section className="space-y-2 px-5 py-4">
      <h3 className="text-xs font-medium text-muted-foreground">{title}</h3>
      {children}
    </section>
  )
}

function ProfileField({
  label,
  children,
}: {
  label: string
  children: ReactNode
}) {
  return (
    <div className="grid grid-cols-[minmax(0,10rem)_minmax(0,1fr)] gap-3 px-3 py-2 text-sm">
      <span className="truncate text-xs leading-5 text-muted-foreground">
        {label}
      </span>
      <div className="min-w-0">{children}</div>
    </div>
  )
}

/**
 * A profile of one linked row in the case page's left drawer: its name,
 * related-case count, every column value, and the other cases that link it.
 * Up/down (buttons or arrow keys) steps through the table's linked rows, the
 * switcher top left changes table, and Escape closes it, like the cases
 * list's quick view.
 */
export function CaseRowProfileDrawer(props: CaseRowProfileDrawerProps) {
  // Mounted only while open, so a closed profile fetches nothing.
  if (props.target === null) return null
  return <CaseRowProfileDrawerContent {...props} target={props.target} />
}

function CaseRowProfileDrawerContent({
  target,
  onTargetChange,
  onClose,
  caseId,
  workspaceId,
  linkedTables,
}: CaseRowProfileDrawerProps & { target: CaseRowProfileTarget }) {
  const table = target
    ? linkedTables.find(
        (linkedTable) => linkedTable.table_id === target.tableId
      )
    : undefined
  const tableName = table?.table_name ?? "Table"
  const columns = table?.columns ?? []

  const {
    data: rows,
    isLoading,
    isPlaceholderData,
    hasNextPage,
    hasPreviousPage,
    currentPage,
    goToNextPage,
    goToPreviousPage,
    goToFirstPage,
  } = useCaseRowsPagination({
    caseId,
    workspaceId,
    tableId: target.tableId,
    limit: PROFILE_ROWS_LIMIT,
  })

  const foundIndex =
    target.rowId !== null
      ? rows.findIndex((row) => row.row_id === target.rowId)
      : -1
  const row = foundIndex >= 0 ? rows[foundIndex] : undefined
  const rowsPending = isLoading || isPlaceholderData
  const pageOffset = currentPage * PROFILE_ROWS_LIMIT
  const focusKey = `${target.tableId}:${target.rowId}`
  // Stepping past a page's edge lands on the first row of the next page or
  // the last row of the previous one.
  const [pendingEdge, setPendingEdge] = useState<"first" | "last" | null>(null)
  // Kept while stepping rows, so ↑/↓ compares the same view of each row.
  const [tab, setTab] = useState<ProfileTab>("entity")
  // A row missing from the current page is looked for from the first page,
  // once per target.
  const [rescannedKey, setRescannedKey] = useState<string | null>(null)
  const isSearching =
    target.rowId !== null &&
    foundIndex < 0 &&
    (hasNextPage || (currentPage > 0 && rescannedKey !== focusKey))
  const canGoPrevious = foundIndex > 0 || (foundIndex === 0 && hasPreviousPage)
  const canGoNext =
    foundIndex >= 0 && (foundIndex < rows.length - 1 || hasNextPage)
  const name = row ? getRowDisplayName(row, columns) : tableName

  // A table switch asks for its first row, and a page step for an edge row,
  // which are only known once loaded.
  useEffect(() => {
    if (rowsPending) return
    if (rows.length > 0 && (pendingEdge !== null || target.rowId === null)) {
      const edgeRow = pendingEdge === "last" ? rows[rows.length - 1] : rows[0]
      setPendingEdge(null)
      onTargetChange({ tableId: target.tableId, rowId: edgeRow.row_id })
      return
    }
    if (pendingEdge !== null) setPendingEdge(null)
    if (foundIndex >= 0) {
      if (rescannedKey !== null) setRescannedKey(null)
      return
    }
    if (!isSearching) return
    if (hasNextPage) {
      goToNextPage()
    } else {
      setRescannedKey(focusKey)
      goToFirstPage()
    }
  })

  const step = (direction: "previous" | "next") => {
    if (rowsPending || foundIndex < 0) return
    const adjacent =
      rows[direction === "next" ? foundIndex + 1 : foundIndex - 1]
    if (adjacent) {
      onTargetChange({ tableId: target.tableId, rowId: adjacent.row_id })
    } else if (direction === "next" && hasNextPage) {
      setPendingEdge("first")
      goToNextPage()
    } else if (direction === "previous" && hasPreviousPage) {
      setPendingEdge("last")
      goToPreviousPage()
    }
  }
  const stepRef = useRef(step)
  stepRef.current = step

  const handleArrowKey = useCallback((event: KeyboardEvent) => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return
    if (
      event.defaultPrevented ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      event.shiftKey ||
      shouldIgnoreArrowKey(event.target)
    ) {
      return
    }
    event.preventDefault()
    stepRef.current(event.key === "ArrowUp" ? "previous" : "next")
  }, [])

  useEffect(() => {
    window.addEventListener("keydown", handleArrowKey)
    return () => window.removeEventListener("keydown", handleArrowKey)
  }, [handleArrowKey])

  const isLoadingRow =
    rowsPending ||
    isSearching ||
    pendingEdge !== null ||
    (target.rowId === null && rows.length > 0)

  // A row clicked in the grid leaves focus there, where the arrow keys are the
  // grid's; move it here so they step through the profile instead. Focus also
  // comes back here when the loading state unmounts a focused tab, so Escape
  // still reaches the drawer.
  const rootRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const focused = document.activeElement
    if (
      focused === null ||
      focused === document.body ||
      focused.closest(".ag-root-wrapper")
    ) {
      rootRef.current?.focus({ preventScroll: true })
    }
  }, [focusKey, isLoadingRow])

  const relatedCount = row?.related_case_count ?? null
  const isRowAvailable = row
    ? row.is_row_available !== false && row.row_data
    : true
  const otherTables = useMemo(
    () => linkedTables.filter((linkedTable) => linkedTable.table_name != null),
    [linkedTables]
  )

  let body: ReactNode
  if (isLoadingRow) {
    body = (
      <div className="space-y-3 p-5">
        <Skeleton className="h-6 w-1/2 rounded" />
        {[...Array(5)].map((_, index) => (
          <Skeleton key={index} className="h-8 rounded-md" />
        ))}
      </div>
    )
  } else if (!row) {
    body = (
      <p className="p-5 text-sm text-muted-foreground">
        This row is no longer linked to the case.
      </p>
    )
  } else {
    body = (
      <>
        <div className="flex items-center gap-3 px-5 pb-3 pt-4">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-lg border bg-muted/40 text-muted-foreground">
            <Table2 className="size-4" />
          </div>
          <div className="min-w-0 space-y-0.5">
            <h2 className="truncate text-base font-semibold">{name}</h2>
            <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <span className="truncate">{tableName}</span>
              {relatedCount !== null && (
                <>
                  <span aria-hidden>·</span>
                  <span className="flex shrink-0 items-center gap-1 tabular-nums">
                    <Layers className="size-3" />
                    {relatedCount} related{" "}
                    {relatedCount === 1 ? "case" : "cases"}
                  </span>
                </>
              )}
            </p>
          </div>
        </div>
        <Tabs
          value={tab}
          onValueChange={(value) => {
            if (isProfileTab(value)) setTab(value)
          }}
        >
          <TabsList className="h-8 w-full justify-start rounded-none bg-transparent p-0 px-2">
            <TabsTrigger value="entity" className={PROFILE_TAB_TRIGGER_CLASS}>
              <LayoutListIcon className="mr-2 size-4" />
              <span>Entity</span>
            </TabsTrigger>
            <TabsTrigger
              value="related-cases"
              className={PROFILE_TAB_TRIGGER_CLASS}
            >
              <Layers className="mr-2 size-4" />
              <span>Related cases</span>
              {relatedCount !== null && (
                <span className="ml-1.5 tabular-nums text-muted-foreground">
                  {relatedCount}
                </span>
              )}
            </TabsTrigger>
          </TabsList>
          <Separator />
          <TabsContent value="entity" className="mt-0">
            <ProfileSection title="Details">
              {isRowAvailable ? (
                <div className="divide-y divide-border/60 rounded-lg border border-border/60 bg-muted/30">
                  {columns.map((column) => (
                    <ProfileField key={column.id} label={column.name}>
                      <ProfileValue value={row.row_data?.[column.name]} />
                    </ProfileField>
                  ))}
                </div>
              ) : (
                <p className="text-sm text-muted-foreground">
                  The source row was deleted from the table.
                </p>
              )}
            </ProfileSection>
            <ProfileSection title="Metadata">
              <div className="divide-y divide-border/60 rounded-lg border border-border/60 bg-muted/30">
                <ProfileField label="Related cases">
                  <span className="tabular-nums">{relatedCount ?? "—"}</span>
                </ProfileField>
                <ProfileField label="Linked">
                  {formatTimestamp(row.created_at)}
                </ProfileField>
                <ProfileField label="Row ID">
                  <span className="break-all font-mono text-xs">
                    {row.row_id}
                  </span>
                </ProfileField>
              </div>
            </ProfileSection>
          </TabsContent>
          <TabsContent value="related-cases" className="mt-0 px-5 py-4">
            <div className="rounded-lg border border-border/60 p-1">
              <CaseRelatedCasesList
                key={`${target.tableId}:${row.row_id}`}
                tableId={target.tableId}
                rowId={row.row_id}
                caseId={caseId}
                workspaceId={workspaceId}
              />
            </div>
          </TabsContent>
        </Tabs>
      </>
    )
  }

  return (
    <CaseValueDrawer
      open
      onOpenChange={(nextOpen) => {
        if (!nextOpen) onClose()
      }}
      title={name}
      description={`Linked row in ${tableName}`}
      hideHeader
    >
      <div
        ref={rootRef}
        tabIndex={-1}
        // The arrow keys step rows from here; the table select would take them.
        {...{ [DRAWER_AUTOFOCUS_ATTRIBUTE]: "" }}
        className="flex h-full flex-col focus:outline-none"
      >
        {/* The drawer's close button sits in this bar's top-right corner. */}
        <div className="flex h-12 shrink-0 items-center justify-between gap-2 border-b px-3 pr-12">
          <Select
            value={target.tableId}
            onValueChange={(tableId) =>
              onTargetChange({ tableId, rowId: null })
            }
          >
            <SelectTrigger
              aria-label="Linked table"
              className="h-7 w-auto max-w-64 gap-1.5 border-none bg-transparent px-2 text-xs font-medium shadow-none hover:bg-muted/60"
            >
              <Table2 className="size-3.5 shrink-0 text-muted-foreground" />
              <SelectValue placeholder="Table" />
            </SelectTrigger>
            <SelectContent>
              {otherTables.map((linkedTable) => (
                <SelectItem
                  key={linkedTable.table_id}
                  value={linkedTable.table_id}
                  className="text-xs"
                >
                  {linkedTable.table_name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <div className="flex items-center gap-1">
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label="Previous row"
              disabled={!canGoPrevious}
              onClick={() => step("previous")}
            >
              <ChevronUp className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label="Next row"
              disabled={!canGoNext}
              onClick={() => step("next")}
            >
              <ChevronDown className="size-4" />
            </Button>
          </div>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto">{body}</div>
        <div className="flex shrink-0 items-center justify-between gap-2 border-t px-3 py-2">
          <span className="flex items-center gap-1 text-xs text-muted-foreground">
            <Kbd>↑</Kbd>
            <Kbd>↓</Kbd>
            <span>to navigate</span>
          </span>
          <div className="flex items-center gap-3 text-xs text-muted-foreground">
            {foundIndex >= 0 && (
              <span className="tabular-nums">
                {pageOffset + foundIndex + 1} of {pageOffset + rows.length}
                {hasNextPage ? "+" : ""}
              </span>
            )}
            <span className="flex items-center gap-1">
              <Kbd>Esc</Kbd>
              <span>to close</span>
            </span>
          </div>
        </div>
      </div>
    </CaseValueDrawer>
  )
}
