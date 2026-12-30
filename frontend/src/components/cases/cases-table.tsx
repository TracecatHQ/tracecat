"use client"

import * as ScrollAreaPrimitive from "@radix-ui/react-scroll-area"
import { useVirtualizer } from "@tanstack/react-virtual"
import { ArrowDownIcon, ArrowUpIcon } from "lucide-react"
import {
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import type {
  CaseDropdownDefinitionRead,
  CaseDurationDefinitionRead,
  CaseFieldReadMinimal,
  CaseReadMinimal,
  CaseTagRead,
  WorkspaceAssignee,
} from "@/client"
import { CaseItem } from "@/components/cases/case-item"
import type { CaseSortField, CaseSortValue } from "@/components/cases/case-sort"
import { ScrollBar } from "@/components/ui/scroll-area"
import { cn } from "@/lib/utils"

// Matches CasesHeader Row 2: w-7 (28px) checkbox slot + gap-2 (8px) before the first filter chip.
const CHECKBOX_WIDTH = 36
const SUMMARY_MIN_WIDTH = 240
const CUSTOM_COLUMN_WIDTH = 140
const HEADER_HEIGHT = 32

interface TableColumn {
  key: string
  label: string
  width: number
  sortField?: CaseSortField
}

const LEADING_COLUMNS: TableColumn[] = [{ key: "id", label: "ID", width: 96 }]

const STATUS_COLUMNS: TableColumn[] = [
  { key: "status", label: "Status", width: 120, sortField: "status" },
  { key: "priority", label: "Priority", width: 104, sortField: "priority" },
  { key: "severity", label: "Severity", width: 104, sortField: "severity" },
  { key: "verdict", label: "Verdict", width: 120 },
]

const TRAILING_COLUMNS: TableColumn[] = [
  { key: "tags", label: "Tags", width: 180, sortField: "tags" },
  { key: "assignee", label: "Assignee", width: 132, sortField: "assignee" },
  { key: "updated", label: "Updated", width: 96, sortField: "updated_at" },
  { key: "created", label: "Created", width: 96, sortField: "created_at" },
]

function toWidth(px: number): string {
  return `${px}px`
}

interface CasesTableProps {
  cases: CaseReadMinimal[]
  /** A promoted exact match, shown above the other rows. */
  exactMatch?: CaseReadMinimal
  exactMatchLabel?: ReactNode
  selectedId: string | null
  selectedCaseIds: Set<string>
  onSelect: (id: string) => void
  onCheckChange: (id: string, checked: boolean) => void
  onDeleteRequest?: (caseData: CaseReadMinimal) => void
  onOpenInSidePanel?: (caseData: CaseReadMinimal) => void
  tags?: CaseTagRead[]
  members?: WorkspaceAssignee[]
  dropdownDefinitions?: CaseDropdownDefinitionRead[]
  fieldMetadataById?: ReadonlyMap<
    string,
    Pick<CaseFieldReadMinimal, "display_name" | "type">
  >
  durationNamesById?: ReadonlyMap<CaseDurationDefinitionRead["id"], string>
  visibleColumnIds?: string[]
  sortBy: CaseSortValue
  onSortByChange: (value: CaseSortValue) => void
  hasNextPage?: boolean
  isFetchingNextPage?: boolean
  onLoadMore?: () => void
}

/**
 * Flat case table with a header row, in the order the server returns.
 *
 * Rows are virtualized and more pages load as the end scrolls into view.
 * Columns keep their minimum widths, so narrow containers scroll sideways.
 */
export function CasesTable({
  cases,
  exactMatch,
  exactMatchLabel,
  selectedId,
  selectedCaseIds,
  onSelect,
  onCheckChange,
  onDeleteRequest,
  onOpenInSidePanel,
  tags,
  members,
  dropdownDefinitions,
  fieldMetadataById,
  durationNamesById,
  visibleColumnIds = [],
  sortBy,
  onSortByChange,
  hasNextPage = false,
  isFetchingNextPage = false,
  onLoadMore,
}: CasesTableProps) {
  const scrollContainerRef = useRef<HTMLDivElement | null>(null)
  const rowsRef = useRef<HTMLDivElement | null>(null)
  const loadMoreRef = useRef<HTMLDivElement | null>(null)
  const [scrollMargin, setScrollMargin] = useState(0)

  const customColumns = useMemo<TableColumn[]>(() => {
    const dropdownNames = new Map(
      (dropdownDefinitions ?? []).map((def) => [def.ref, def.name])
    )
    return visibleColumnIds.map((columnId) => {
      const [kind, ...rest] = columnId.split(":")
      const id = rest.join(":")
      let label = id
      if (kind === "dropdown") {
        label = dropdownNames.get(id) ?? id
      } else if (kind === "field") {
        label = fieldMetadataById?.get(id)?.display_name ?? id
      } else if (kind === "duration") {
        label = durationNamesById?.get(id) ?? "Duration"
      }
      return { key: columnId, label, width: CUSTOM_COLUMN_WIDTH }
    })
  }, [
    visibleColumnIds,
    dropdownDefinitions,
    fieldMetadataById,
    durationNamesById,
  ])

  const fixedColumns = [
    ...LEADING_COLUMNS,
    ...STATUS_COLUMNS,
    ...customColumns,
    ...TRAILING_COLUMNS,
  ]
  const gridTemplateColumns = [
    toWidth(CHECKBOX_WIDTH),
    ...LEADING_COLUMNS.map((column) => toWidth(column.width)),
    `minmax(${SUMMARY_MIN_WIDTH}px, 1fr)`,
    ...[...STATUS_COLUMNS, ...customColumns, ...TRAILING_COLUMNS].map(
      (column) => toWidth(column.width)
    ),
    "28px",
  ].join(" ")
  // Row padding (pl-3 + pr-3) plus every column's minimum width.
  const minWidth =
    24 +
    28 +
    CHECKBOX_WIDTH +
    SUMMARY_MIN_WIDTH +
    fixedColumns.reduce((total, column) => total + column.width, 0)

  useLayoutEffect(() => {
    const rows = rowsRef.current
    if (!rows) {
      return
    }
    const update = () => setScrollMargin(rows.offsetTop)
    update()
    const observer = new ResizeObserver(update)
    if (rows.parentElement) {
      observer.observe(rows.parentElement)
    }
    return () => observer.disconnect()
  }, [exactMatch])

  const rowVirtualizer = useVirtualizer({
    count: cases.length,
    getScrollElement: () => scrollContainerRef.current,
    estimateSize: () => 41,
    overscan: 8,
    scrollMargin,
    getItemKey: (index) => cases[index]?.id ?? index,
  })

  useEffect(() => {
    if (!hasNextPage || !onLoadMore) {
      return
    }
    const root = scrollContainerRef.current
    const target = loadMoreRef.current
    if (!root || !target) {
      return
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (
          entries.some((entry) => entry.isIntersecting) &&
          !isFetchingNextPage
        ) {
          onLoadMore()
        }
      },
      { root, rootMargin: "300px 0px" }
    )
    observer.observe(target)
    return () => observer.disconnect()
  }, [hasNextPage, isFetchingNextPage, onLoadMore])

  function handleSort(field: CaseSortField) {
    if (sortBy.field === field) {
      onSortByChange({
        field,
        direction: sortBy.direction === "asc" ? "desc" : "asc",
      })
    } else {
      onSortByChange({ field, direction: "desc" })
    }
  }

  function renderRow(caseData: CaseReadMinimal) {
    return (
      <CaseItem
        caseData={caseData}
        isSelected={selectedId === caseData.id}
        isChecked={selectedCaseIds.has(caseData.id)}
        onCheckChange={(checked) => onCheckChange(caseData.id, checked)}
        onClick={() => onSelect(caseData.id)}
        onDeleteRequest={onDeleteRequest}
        onOpenInSidePanel={onOpenInSidePanel}
        tags={tags}
        members={members}
        dropdownDefinitions={dropdownDefinitions}
        fieldMetadataById={fieldMetadataById}
        durationNamesById={durationNamesById}
        visibleColumnIds={visibleColumnIds}
        layout="columns"
        gridTemplateColumns={gridTemplateColumns}
      />
    )
  }

  const headerCells: ReactNode[] = [
    <div key="select" role="columnheader" aria-label="Select" />,
    ...LEADING_COLUMNS.map((column) => (
      <HeaderCell
        key={column.key}
        column={column}
        sortBy={sortBy}
        onSort={handleSort}
      />
    )),
    <div key="summary" role="columnheader" className="truncate pr-3 text-left">
      Summary
    </div>,
    ...[...STATUS_COLUMNS, ...customColumns, ...TRAILING_COLUMNS].map(
      (column) => (
        <HeaderCell
          key={column.key}
          column={column}
          sortBy={sortBy}
          onSort={handleSort}
        />
      )
    ),
  ]

  return (
    <ScrollAreaPrimitive.Root
      type="auto"
      className="relative h-full overflow-hidden"
    >
      <ScrollAreaPrimitive.Viewport
        ref={scrollContainerRef}
        className="size-full"
        role="grid"
        aria-label="Cases"
      >
        <div style={{ minWidth }}>
          <div
            role="row"
            className="sticky top-0 z-10 grid items-center border-b bg-background pl-3 pr-3 text-xs font-medium text-muted-foreground"
            style={{ gridTemplateColumns, height: HEADER_HEIGHT }}
          >
            {headerCells}
          </div>
          {exactMatch && (
            <section aria-label="Exact match" className="border-b">
              {exactMatchLabel}
              {renderRow(exactMatch)}
            </section>
          )}
          <div
            ref={rowsRef}
            className="relative w-full"
            style={{ height: `${rowVirtualizer.getTotalSize()}px` }}
          >
            {rowVirtualizer.getVirtualItems().map((virtualItem) => {
              const caseData = cases[virtualItem.index]
              if (!caseData) {
                return null
              }
              return (
                <div
                  key={virtualItem.key}
                  data-index={virtualItem.index}
                  ref={rowVirtualizer.measureElement}
                  className="absolute left-0 top-0 w-full"
                  style={{
                    transform: `translateY(${virtualItem.start - scrollMargin}px)`,
                  }}
                >
                  {renderRow(caseData)}
                </div>
              )
            })}
          </div>
          {(hasNextPage || isFetchingNextPage) && (
            <div
              ref={loadMoreRef}
              className="flex h-10 items-center justify-center text-xs text-muted-foreground"
            >
              {isFetchingNextPage
                ? "Loading more cases..."
                : "Scroll to load more"}
            </div>
          )}
        </div>
      </ScrollAreaPrimitive.Viewport>
      {/* Start below the sticky header so it never covers the thumb. */}
      <ScrollBar
        orientation="vertical"
        className="h-auto"
        style={{ top: HEADER_HEIGHT }}
      />
      <ScrollBar orientation="horizontal" />
      <ScrollAreaPrimitive.Corner />
    </ScrollAreaPrimitive.Root>
  )
}

function HeaderCell({
  column,
  sortBy,
  onSort,
}: {
  column: TableColumn
  sortBy: CaseSortValue
  onSort: (field: CaseSortField) => void
}) {
  const { sortField } = column
  if (!sortField) {
    return (
      <div role="columnheader" className="truncate pr-3">
        {column.label}
      </div>
    )
  }
  const isSorted = sortBy.field === sortField
  const SortIcon = sortBy.direction === "asc" ? ArrowUpIcon : ArrowDownIcon
  let ariaSort: "ascending" | "descending" | "none" = "none"
  if (isSorted) {
    ariaSort = sortBy.direction === "asc" ? "ascending" : "descending"
  }
  return (
    <div role="columnheader" aria-sort={ariaSort} className="min-w-0 pr-3">
      <button
        type="button"
        onClick={() => onSort(sortField)}
        title={`Sort by ${column.label.toLowerCase()}`}
        className={cn(
          "flex max-w-full items-center gap-1 rounded-sm text-left transition-colors hover:text-foreground",
          isSorted && "text-foreground"
        )}
      >
        <span className="truncate">{column.label}</span>
        {isSorted && <SortIcon className="size-3 shrink-0" />}
      </button>
    </div>
  )
}
