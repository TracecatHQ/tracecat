"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import * as ScrollAreaPrimitive from "@radix-ui/react-scroll-area"
import { ArrowDownIcon, ArrowUpIcon, WorkflowIcon } from "lucide-react"
import Link from "next/link"
import type { ResponseActionRead, ResponseActionSortBy } from "@/client"
import type { ListSortValue } from "@/components/list-sort-select"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import { PAGE_LIST_SCROLL_ROW_GUTTER_CLASS } from "@/components/page-toolbar"
import {
  DefendTacticBadges,
  DefendTechniqueBadges,
} from "@/components/response-actions/defend-techniques"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { ResponseActionTypeBadge } from "@/components/response-actions/response-action-type-badge"
import { CreatedAtTimestamp, UpdatedAtTimestamp } from "@/components/timestamps"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  RowMenu,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { ScrollBar } from "@/components/ui/scroll-area"
import { cn } from "@/lib/utils"

const HEADER_HEIGHT = 36
const MIN_WIDTH = 880

interface TableColumn {
  key: string
  label: string
  width: number
  sortField?: ResponseActionSortBy
}

function usedByLabel(taskCount: number): string {
  if (taskCount === 0) {
    return "-"
  }
  return taskCount === 1 ? "1 task" : `${taskCount} tasks`
}

const COLUMNS: TableColumn[] = [
  { key: "type", label: "Type", width: 112 },
  { key: "tactics", label: "D3FEND tactics", width: 120 },
  { key: "techniques", label: "D3FEND techniques", width: 0 },
  { key: "revertible", label: "Revertible", width: 80 },
  { key: "tasks", label: "Used by", width: 64 },
  { key: "updated", label: "Updated", width: 72, sortField: "updated_at" },
  { key: "created", label: "Created", width: 72, sortField: "created_at" },
  { key: "menu", label: "", width: 36 },
]

const GRID_TEMPLATE_COLUMNS = [
  "minmax(0, 1fr)",
  ...COLUMNS.map((column) =>
    column.key === "techniques" ? "minmax(0, 1fr)" : `${column.width}px`
  ),
].join(" ")

const statusBadgeClassName = "h-5 shrink-0 px-2 text-[10px] font-normal"

/** Props for {@link ResponseActionsTable}. */
export interface ResponseActionsTableProps {
  responseActions: ResponseActionRead[]
  workspaceId: string
  /** Whether the viewer may edit or remove a response action. */
  canEdit: (responseAction: ResponseActionRead) => boolean
  sort: ListSortValue<ResponseActionSortBy>
  onSortChange: (value: ListSortValue<ResponseActionSortBy>) => void
  onDelete: (responseAction: ResponseActionRead) => void
  /** Open the response action's editor drawer. */
  onEdit: (responseAction: ResponseActionRead) => void
  hasNextPage?: boolean
  isFetchingNextPage?: boolean
  onLoadMore?: () => void
}

/**
 * Response actions as a table with a sticky, sortable header, in the order the
 * server returns. Columns keep their minimum widths, so narrow containers
 * scroll sideways.
 */
export function ResponseActionsTable({
  responseActions,
  workspaceId,
  canEdit,
  sort,
  onSortChange,
  onDelete,
  onEdit,
  hasNextPage = false,
  isFetchingNextPage = false,
  onLoadMore,
}: ResponseActionsTableProps) {
  function handleSort(field: ResponseActionSortBy) {
    if (sort.field === field) {
      onSortChange({
        field,
        direction: sort.direction === "asc" ? "desc" : "asc",
      })
      return
    }
    onSortChange({ field, direction: field === "name" ? "asc" : "desc" })
  }

  return (
    <ScrollAreaPrimitive.Root
      type="auto"
      className="relative h-full overflow-hidden"
    >
      <ScrollAreaPrimitive.Viewport
        className="size-full"
        role="grid"
        aria-label="Response actions"
      >
        <div style={{ minWidth: MIN_WIDTH }}>
          <div
            role="row"
            className={cn(
              "sticky top-0 z-10 grid items-center border-b bg-background text-xs font-medium text-muted-foreground",
              PAGE_LIST_SCROLL_ROW_GUTTER_CLASS
            )}
            style={{
              gridTemplateColumns: GRID_TEMPLATE_COLUMNS,
              height: HEADER_HEIGHT,
            }}
          >
            <HeaderCell
              column={{
                key: "name",
                label: "Name",
                width: 0,
                sortField: "name",
              }}
              sort={sort}
              onSort={handleSort}
            />
            {COLUMNS.map((column) => (
              <HeaderCell
                key={column.key}
                column={column}
                sort={sort}
                onSort={handleSort}
              />
            ))}
          </div>
          {responseActions.map((responseAction) => (
            <ResponseActionTableRow
              key={responseAction.id}
              responseAction={responseAction}
              workspaceId={workspaceId}
              canManage={canEdit(responseAction)}
              onDelete={onDelete}
              onEdit={onEdit}
            />
          ))}
          {hasNextPage ? (
            <div className="flex justify-center py-3">
              <Button
                variant="ghost"
                size="sm"
                className="h-7 text-xs"
                disabled={isFetchingNextPage}
                onClick={onLoadMore}
              >
                {isFetchingNextPage ? "Loading..." : "Load more"}
              </Button>
            </div>
          ) : null}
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
  sort,
  onSort,
}: {
  column: TableColumn
  sort: ListSortValue<ResponseActionSortBy>
  onSort: (field: ResponseActionSortBy) => void
}) {
  const { sortField } = column
  if (!sortField) {
    return (
      <div role="columnheader" className="truncate pr-3">
        {column.label}
      </div>
    )
  }
  const isSorted = sort.field === sortField
  const SortIcon = sort.direction === "asc" ? ArrowUpIcon : ArrowDownIcon
  let ariaSort: "ascending" | "descending" | "none" = "none"
  if (isSorted) {
    ariaSort = sort.direction === "asc" ? "ascending" : "descending"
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

function ResponseActionTableRow({
  responseAction,
  workspaceId,
  canManage,
  onDelete,
  onEdit,
}: {
  responseAction: ResponseActionRead
  workspaceId: string
  canManage: boolean
  onDelete: (responseAction: ResponseActionRead) => void
  /** Open the response action's editor drawer. */
  onEdit: (responseAction: ResponseActionRead) => void
}) {
  const isWorkflow = responseAction.kind === "workflow"
  const isAgent = responseAction.kind === "agent"
  const techniques = responseAction.classification?.defend ?? []
  const taskCount = responseAction.task_count ?? 0
  const inUse = taskCount > 0

  return (
    <RowMenuTarget>
      <div
        role="row"
        onClick={() => onEdit(responseAction)}
        className={cn(
          "grid min-h-11 cursor-pointer items-center border-b border-border/50 py-2 transition-colors hover:bg-muted/50",
          PAGE_LIST_SCROLL_ROW_GUTTER_CLASS
        )}
        style={{ gridTemplateColumns: GRID_TEMPLATE_COLUMNS }}
      >
        <div role="gridcell" className="flex min-w-0 items-center gap-2.5 pr-3">
          <ResponseActionIcon
            responseAction={responseAction}
            className="size-6 shrink-0 rounded border"
            iconClassName="size-3.5"
            fallback={
              <span className="flex size-6 shrink-0 items-center justify-center rounded border">
                <WorkflowIcon className="size-3.5 text-muted-foreground" />
              </span>
            }
          />
          <span
            className="truncate text-xs font-medium"
            title={responseAction.title}
          >
            {responseAction.title}
          </span>
          <ManagedResourceStatus
            resourceType="response_action"
            id={responseAction.id}
            name={responseAction.title}
            compact
          />
        </div>
        <div
          role="gridcell"
          className="flex min-w-0 flex-wrap items-center gap-1 overflow-hidden pr-3"
        >
          <ResponseActionTypeBadge responseAction={responseAction} />
          {isWorkflow && responseAction.workflow_published === false ? (
            <Badge variant="outline" className={statusBadgeClassName}>
              Not published
            </Badge>
          ) : null}
          {!isWorkflow && responseAction.available === false ? (
            <Badge variant="outline" className={statusBadgeClassName}>
              Unavailable
            </Badge>
          ) : null}
        </div>
        <div role="gridcell" className="min-w-0 overflow-hidden pr-3">
          <DefendTacticBadges techniques={techniques} />
        </div>
        <div role="gridcell" className="min-w-0 overflow-hidden pr-3">
          <DefendTechniqueBadges techniques={techniques} />
        </div>
        <div
          role="gridcell"
          className="truncate pr-3 text-xs text-muted-foreground"
          title={revertedBy(responseAction)}
        >
          {responseAction.revertible ? "True" : "False"}
        </div>
        <div
          role="gridcell"
          className="truncate pr-3 text-xs tabular-nums text-muted-foreground"
        >
          {usedByLabel(taskCount)}
        </div>
        <div role="gridcell" className="min-w-0 pr-3">
          <UpdatedAtTimestamp updatedAt={responseAction.updated_at} />
        </div>
        <div role="gridcell" className="min-w-0 pr-3">
          <CreatedAtTimestamp createdAt={responseAction.created_at} />
        </div>
        <div
          role="gridcell"
          className="flex justify-end"
          onClick={(event) => event.stopPropagation()}
        >
          <RowMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="ghost" className="size-7 p-0">
                <span className="sr-only">Open menu</span>
                <DotsHorizontalIcon className="size-4" />
              </Button>
            </DropdownMenuTrigger>
            <RowMenuContent align="end">
              {isWorkflow && responseAction.workflow_id ? (
                <RowMenuItem asChild>
                  <Link
                    href={`/workspaces/${workspaceId}/workflows/${responseAction.workflow_id}`}
                  >
                    Open workflow
                  </Link>
                </RowMenuItem>
              ) : null}
              <RowMenuItem onSelect={() => onEdit(responseAction)}>
                {canManage ? "Edit" : "View"}
              </RowMenuItem>
              {isAgent && responseAction.agent_preset_id ? (
                <RowMenuItem asChild>
                  <Link
                    href={`/workspaces/${workspaceId}/agents/${responseAction.agent_preset_id}`}
                  >
                    Open agent
                  </Link>
                </RowMenuItem>
              ) : null}
              {canManage ? (
                <RowMenuItem
                  disabled={inUse}
                  className="text-destructive focus:text-destructive"
                  onSelect={() => onDelete(responseAction)}
                >
                  {inUse ? "Remove (in use by tasks)" : "Remove"}
                </RowMenuItem>
              ) : null}
            </RowMenuContent>
          </RowMenu>
        </div>
      </div>
    </RowMenuTarget>
  )
}

function revertedBy(responseAction: ResponseActionRead): string | undefined {
  const revert = responseAction.revert
  if (!revert) return undefined
  const target =
    revert.action_name ??
    revert.agent_name ??
    revert.agent ??
    revert.workflow_title ??
    revert.workflow_id
  return `Reverted by ${target}`
}
