"use client"

import { type LucideIcon, PencilIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { useMemo } from "react"
import type { RowChangeOperation, TableRowChangeRead } from "@/client"
import { ChangeActor, usersById } from "@/components/audit/change-actor"
import { InlineDotSeparator } from "@/components/separator"
import { compactTimeAgo } from "@/components/timestamps"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { useTableRowHistory } from "@/hooks/use-table-row-history"
import type { User } from "@/lib/auth"
import { formatChangeValue } from "@/lib/change-values"

const SYSTEM_COLUMNS = new Set(["id", "created_at", "updated_at"])

const OPERATIONS: Record<
  RowChangeOperation,
  { icon: LucideIcon; verb: string }
> = {
  insert: { icon: PlusIcon, verb: "inserted the row" },
  update: { icon: PencilIcon, verb: "updated" },
  delete: { icon: Trash2Icon, verb: "deleted the row" },
}

/**
 * A sheet listing one table row's recorded changes, newest first: what
 * changed (old → new) and who changed it. Fetches only while open.
 */
export function TableRowHistorySheet({
  workspaceId,
  tableId,
  rowId,
  open,
  onOpenChange,
}: {
  workspaceId: string
  tableId: string
  rowId: string
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent className="flex w-[min(36rem,100vw)] flex-col gap-4 sm:max-w-none">
        <SheetHeader>
          <SheetTitle>Row history</SheetTitle>
          <SheetDescription className="truncate font-mono text-xs">
            {rowId}
          </SheetDescription>
        </SheetHeader>
        {open && (
          <RowHistoryList
            workspaceId={workspaceId}
            tableId={tableId}
            rowId={rowId}
          />
        )}
      </SheetContent>
    </Sheet>
  )
}

function RowHistoryList({
  workspaceId,
  tableId,
  rowId,
}: {
  workspaceId: string
  tableId: string
  rowId: string
}) {
  const {
    items: changes,
    users,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useTableRowHistory({ workspaceId, tableId, rowId })
  const userMap = useMemo(() => usersById(users), [users])

  if (isLoading) {
    return <p className="text-xs text-muted-foreground">Loading history...</p>
  }
  if (error) {
    return (
      <p className="text-xs text-destructive">
        Couldn&apos;t load the history: {error.message}
      </p>
    )
  }
  if (changes.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">
        No recorded changes. Rows written while history was off have none.
      </p>
    )
  }
  return (
    <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-2">
      {changes.map((change) => (
        <RowChange key={change.id} change={change} users={userMap} />
      ))}
      {hasNextPage && (
        <Button
          variant="outline"
          size="sm"
          disabled={isFetchingNextPage}
          onClick={fetchNextPage}
        >
          {isFetchingNextPage ? "Loading..." : "Load more"}
        </Button>
      )}
    </div>
  )
}

function RowChange({
  change,
  users,
}: {
  change: TableRowChangeRead
  users: Record<string, User>
}) {
  const { icon: Icon, verb } = OPERATIONS[change.operation]
  const values = changedValues(change)
  const createdAt = new Date(change.created_at)
  return (
    <div className="space-y-1.5 text-xs">
      <div className="flex flex-wrap items-center gap-1">
        <Icon className="size-3 text-muted-foreground" />
        <ChangeActor actor={change.actor} users={users} />
        <span>{verb}</span>
        <InlineDotSeparator />
        <span
          className="text-muted-foreground"
          title={createdAt.toLocaleString()}
        >
          {compactTimeAgo(createdAt)}
        </span>
      </div>
      {values.length > 0 && (
        <dl className="space-y-1 pl-4">
          {values.map(({ column, before, after }) => (
            <div key={column} className="flex flex-wrap items-baseline gap-1">
              <dt className="font-medium">{column}</dt>
              <dd className="flex min-w-0 flex-wrap items-baseline gap-1 font-mono text-muted-foreground">
                {change.operation === "update" && (
                  <>
                    <span className="break-all line-through">
                      {formatChangeValue(before)}
                    </span>
                    <span>→</span>
                  </>
                )}
                <span className="break-all text-foreground">
                  {formatChangeValue(
                    change.operation === "delete" ? before : after
                  )}
                </span>
              </dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  )
}

/** The user columns a change shows: changed ones for an update, all others. */
function changedValues(
  change: TableRowChangeRead
): { column: string; before: unknown; after: unknown }[] {
  const old = change.old ?? {}
  const next = change.new ?? {}
  const columns = Object.keys(
    change.operation === "delete" ? old : next
  ).filter((column) => !SYSTEM_COLUMNS.has(column))
  return columns.map((column) => ({
    column,
    before: old[column],
    after: next[column],
  }))
}
