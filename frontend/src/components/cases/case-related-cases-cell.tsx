"use client"

import type { ColDef } from "ag-grid-community"
import type { CustomCellRendererProps } from "ag-grid-react"
import { Layers } from "lucide-react"
import { useState } from "react"
import type { TableRowRead } from "@/client"
import { CaseRelatedCasePreviewList } from "@/components/cases/case-related-case-preview-list"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { Skeleton } from "@/components/ui/skeleton"
import { useLinkedCases } from "@/hooks/use-linked-cases"
import { getRelatedCaseCount } from "@/lib/cases/case-rows"

/** Column id of the pinned related-cases column. */
export const RELATED_CASES_COLUMN_ID = "__tc_related_cases"

interface RelatedCasesCellParams extends CustomCellRendererProps<TableRowRead> {
  caseId: string
  workspaceId: string
  tableId: string
}

/**
 * The related-cases count for a linked row. Hovering a non-zero count lists
 * those cases, fetched only once the card opens.
 */
function RelatedCasesCell({
  data,
  caseId,
  workspaceId,
  tableId,
}: RelatedCasesCellParams) {
  const [open, setOpen] = useState(false)
  const count = data ? getRelatedCaseCount(data) : null
  if (!data || count === null) {
    return null
  }
  if (count === 0) {
    return (
      <span className="flex h-full items-center gap-1 text-xs text-muted-foreground/60 tabular-nums">
        <Layers className="size-3" />0
      </span>
    )
  }
  return (
    <HoverCard
      open={open}
      onOpenChange={setOpen}
      openDelay={250}
      closeDelay={100}
    >
      <HoverCardTrigger asChild>
        <span
          className="flex h-full items-center gap-1 text-xs font-medium tabular-nums"
          aria-label={`${count} related ${count === 1 ? "case" : "cases"}`}
        >
          <Layers className="size-3 text-muted-foreground" />
          {count}
        </span>
      </HoverCardTrigger>
      <HoverCardContent
        side="right"
        align="start"
        collisionPadding={8}
        className="w-80 p-1"
      >
        {open && (
          <RelatedCasesHoverList
            caseId={caseId}
            workspaceId={workspaceId}
            tableId={tableId}
            rowId={data.id}
            count={count}
          />
        )}
      </HoverCardContent>
    </HoverCard>
  )
}

function RelatedCasesHoverList({
  caseId,
  workspaceId,
  tableId,
  rowId,
  count,
}: {
  caseId: string
  workspaceId: string
  tableId: string
  rowId: string
  count: number
}) {
  const { linkedCases, linkedCasesIsLoading, linkedCasesError } =
    useLinkedCases({ workspaceId, tableId, rowId, excludeCaseId: caseId })
  const hiddenCount = count - linkedCases.length

  let content
  if (linkedCasesIsLoading) {
    content = (
      <div className="space-y-1 p-1">
        {[...Array(Math.min(count, 3))].map((_, index) => (
          <Skeleton key={index} className="h-5 rounded-sm" />
        ))}
      </div>
    )
  } else if (linkedCasesError) {
    content = (
      <p className="px-2 py-1 text-xs text-muted-foreground">
        Failed to load related cases.
      </p>
    )
  } else {
    content = (
      <>
        <CaseRelatedCasePreviewList
          cases={linkedCases}
          workspaceId={workspaceId}
        />
        {hiddenCount > 0 && (
          <p className="px-2 py-1 text-xs text-muted-foreground">
            +{hiddenCount} more
          </p>
        )}
      </>
    )
  }

  return (
    <div className="flex flex-col">
      <p className="px-2 pb-1 pt-0.5 text-xs font-medium text-muted-foreground">
        {count} related {count === 1 ? "case" : "cases"}
      </p>
      {content}
    </div>
  )
}

/**
 * Column def for the pinned related-cases count, for `TableRowsGrid`'s
 * `pinnedColumnDefs`. Memoize on the ids.
 */
export function buildRelatedCasesColumnDef({
  caseId,
  workspaceId,
  tableId,
}: {
  caseId: string
  workspaceId: string
  tableId: string
}): ColDef<TableRowRead> {
  return {
    colId: RELATED_CASES_COLUMN_ID,
    headerName: "Cases",
    headerTooltip: "Other cases linking this row",
    width: 76,
    minWidth: 76,
    maxWidth: 76,
    resizable: false,
    sortable: false,
    editable: false,
    suppressMovable: true,
    lockPinned: true,
    valueGetter: (params) =>
      params.data ? getRelatedCaseCount(params.data) : null,
    cellRenderer: RelatedCasesCell,
    cellRendererParams: { caseId, workspaceId, tableId },
  }
}
