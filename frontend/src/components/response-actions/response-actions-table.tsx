"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import * as ScrollAreaPrimitive from "@radix-ui/react-scroll-area"
import { ArrowDownIcon, ArrowUpIcon, WorkflowIcon } from "lucide-react"
import Link from "next/link"
import type { ResponseActionRead, ResponseActionSortBy } from "@/client"
import type { ListSortValue } from "@/components/list-sort-select"
import {
  DefendTacticBadges,
  DefendTechniqueBadges,
} from "@/components/response-actions/defend-techniques"
import type { ResponseActionCallKind } from "@/components/response-actions/response-action-call-dialog"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { ResponseActionTypeBadge } from "@/components/response-actions/response-action-type-badge"
import { CreatedAtTimestamp, UpdatedAtTimestamp } from "@/components/timestamps"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { ScrollBar } from "@/components/ui/scroll-area"
import { cn } from "@/lib/utils"

const HEADER_HEIGHT = 32
const NAME_MIN_WIDTH = 220
const TECHNIQUES_MIN_WIDTH = 320
const ROW_PADDING = 24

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
  { key: "type", label: "Type", width: 160 },
  { key: "tactics", label: "D3FEND tactics", width: 160 },
  { key: "techniques", label: "D3FEND techniques", width: 0 },
  { key: "revertible", label: "Revertible", width: 88 },
  { key: "tasks", label: "Used by", width: 80 },
  { key: "updated", label: "Updated", width: 88, sortField: "updated_at" },
  { key: "created", label: "Created", width: 88, sortField: "created_at" },
  { key: "menu", label: "", width: 36 },
]

// Name and techniques share the spare width; techniques get more so
// technique names show in full.
const GRID_TEMPLATE_COLUMNS = [
  `minmax(${NAME_MIN_WIDTH}px, 1fr)`,
  ...COLUMNS.map((column) =>
    column.key === "techniques"
      ? `minmax(${TECHNIQUES_MIN_WIDTH}px, 1.6fr)`
      : `${column.width}px`
  ),
].join(" ")

const MIN_WIDTH =
  ROW_PADDING +
  NAME_MIN_WIDTH +
  TECHNIQUES_MIN_WIDTH +
  COLUMNS.reduce((total, column) => total + column.width, 0)

const statusBadgeClassName = "h-5 shrink-0 px-2 text-[10px] font-normal"

/** Props for {@link ResponseActionsTable}. */
export interface ResponseActionsTableProps {
  responseActions: ResponseActionRead[]
  workspaceId: string
  canManage: boolean
  sort: ListSortValue<ResponseActionSortBy>
  onSortChange: (value: ListSortValue<ResponseActionSortBy>) => void
  onDelete: (responseAction: ResponseActionRead) => void
  onEditInputs: (responseAction: ResponseActionRead) => void
  onEditAgent: (responseAction: ResponseActionRead) => void
  onEditCall: (
    responseAction: ResponseActionRead,
    kind: ResponseActionCallKind
  ) => void
  onEditIcon: (responseAction: ResponseActionRead) => void
  onEditDetails: (responseAction: ResponseActionRead) => void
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
  canManage,
  sort,
  onSortChange,
  onDelete,
  onEditInputs,
  onEditAgent,
  onEditCall,
  onEditIcon,
  onEditDetails,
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
            className="sticky top-0 z-10 grid items-center border-b bg-background px-3 text-xs font-medium text-muted-foreground"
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
              canManage={canManage}
              onDelete={onDelete}
              onEditInputs={onEditInputs}
              onEditAgent={onEditAgent}
              onEditCall={onEditCall}
              onEditIcon={onEditIcon}
              onEditDetails={onEditDetails}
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
  onEditInputs,
  onEditAgent,
  onEditCall,
  onEditIcon,
  onEditDetails,
}: {
  responseAction: ResponseActionRead
  workspaceId: string
  canManage: boolean
  onDelete: (responseAction: ResponseActionRead) => void
  onEditInputs: (responseAction: ResponseActionRead) => void
  onEditAgent: (responseAction: ResponseActionRead) => void
  onEditCall: (
    responseAction: ResponseActionRead,
    kind: ResponseActionCallKind
  ) => void
  onEditIcon: (responseAction: ResponseActionRead) => void
  onEditDetails: (responseAction: ResponseActionRead) => void
}) {
  const isWorkflow = responseAction.kind === "workflow"
  const isAgent = responseAction.kind === "agent"
  let subtitle = responseAction.action_name
  if (isWorkflow) {
    subtitle = responseAction.workflow_alias ?? responseAction.description
  } else if (isAgent) {
    subtitle = responseAction.agent
  }
  const techniques = responseAction.classification?.defend ?? []
  const taskCount = responseAction.task_count ?? 0
  const inUse = taskCount > 0

  return (
    <div
      role="row"
      className="grid min-h-11 items-center border-b border-border/50 px-3 py-1.5 transition-colors hover:bg-muted/50"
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
        <div className="min-w-0">
          <div className="truncate text-xs font-medium">
            {responseAction.title}
          </div>
          <div className="truncate text-[11px] text-muted-foreground">
            <span className="font-mono">{responseAction.ref}</span>
            {subtitle && subtitle !== responseAction.ref ? (
              <span
                className={cn(
                  !(isWorkflow && !responseAction.workflow_alias) && "font-mono"
                )}
              >
                {" · "}
                {subtitle}
              </span>
            ) : null}
          </div>
        </div>
      </div>
      <div
        role="gridcell"
        className="flex min-w-0 items-center gap-1 overflow-hidden pr-3"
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
      <div role="gridcell" className="min-w-0 pr-3">
        <DefendTacticBadges techniques={techniques} />
      </div>
      <div role="gridcell" className="min-w-0 pr-3">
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
      <div role="gridcell" className="flex justify-end">
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" className="size-7 p-0">
              <span className="sr-only">Open menu</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            {isWorkflow && responseAction.workflow_id ? (
              <DropdownMenuItem asChild>
                <Link
                  href={`/workspaces/${workspaceId}/workflows/${responseAction.workflow_id}`}
                >
                  Open workflow
                </Link>
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem onSelect={() => onEditDetails(responseAction)}>
                Edit details
              </DropdownMenuItem>
            ) : null}
            {canManage && isWorkflow ? (
              <DropdownMenuItem onSelect={() => onEditIcon(responseAction)}>
                Edit icon
              </DropdownMenuItem>
            ) : null}
            {isAgent && responseAction.agent_preset_id ? (
              <DropdownMenuItem asChild>
                <Link
                  href={`/workspaces/${workspaceId}/agents/${responseAction.agent_preset_id}`}
                >
                  Open agent
                </Link>
              </DropdownMenuItem>
            ) : null}
            {canManage && isAgent ? (
              <DropdownMenuItem onSelect={() => onEditAgent(responseAction)}>
                Edit agent
              </DropdownMenuItem>
            ) : null}
            {canManage && !isAgent ? (
              <DropdownMenuItem onSelect={() => onEditInputs(responseAction)}>
                Edit inputs
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem
                onSelect={() => onEditCall(responseAction, "check")}
              >
                Edit check
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem
                onSelect={() => onEditCall(responseAction, "revert")}
              >
                Edit revert
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem
                disabled={inUse}
                className="text-destructive focus:text-destructive"
                onSelect={() => onDelete(responseAction)}
              >
                {inUse ? "Remove (in use by tasks)" : "Remove"}
              </DropdownMenuItem>
            ) : null}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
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
