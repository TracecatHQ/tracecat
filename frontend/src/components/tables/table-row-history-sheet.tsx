"use client"

import { type LucideIcon, PencilIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { useMemo } from "react"
import type { RowChangeOperation, TableRowChangeRead } from "@/client"
import {
  ActorVia,
  getFeedActor,
  getOnBehalfOf,
} from "@/components/cases/case-event-actor"
import { EventActor } from "@/components/cases/cases-feed-event"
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
import { User } from "@/lib/auth"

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
    changes,
    users,
    changesIsLoading,
    changesError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useTableRowHistory({ workspaceId, tableId, rowId })
  const userMap = useMemo(() => {
    const result: Record<string, User> = {}
    for (const user of users) {
      result[user.id] = new User(user)
    }
    return result
  }, [users])

  if (changesIsLoading) {
    return <p className="text-xs text-muted-foreground">Loading history...</p>
  }
  if (changesError) {
    return (
      <p className="text-xs text-destructive">
        Couldn't load the history: {changesError.message}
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
          onClick={() => void fetchNextPage()}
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
        <RowChangeActor change={change} users={users} />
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
                      {formatValue(before)}
                    </span>
                    <span>→</span>
                  </>
                )}
                <span className="break-all text-foreground">
                  {formatValue(change.operation === "delete" ? before : after)}
                </span>
              </dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  )
}

function RowChangeActor({
  change,
  users,
}: {
  change: TableRowChangeRead
  users: Record<string, User>
}) {
  const { actor } = change
  if (!actor) {
    return <span className="font-medium">Unknown</span>
  }
  const source = { actor }
  const onBehalfOf = getOnBehalfOf(source, users)
  return (
    <>
      <EventActor user={getFeedActor(source, users)} />
      {onBehalfOf && (
        <span className="text-muted-foreground">
          for <EventActor user={onBehalfOf} />
        </span>
      )}
      <span className="text-muted-foreground">
        <ActorVia actor={actor} />
      </span>
    </>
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

function isTruncated(
  value: unknown
): value is { truncated: true; bytes: number } {
  return (
    typeof value === "object" &&
    value !== null &&
    "truncated" in value &&
    value.truncated === true &&
    "bytes" in value &&
    typeof value.bytes === "number"
  )
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "empty"
  }
  if (isTruncated(value)) {
    return `(large value, ${value.bytes.toLocaleString()} bytes)`
  }
  if (typeof value === "string") {
    return value
  }
  return JSON.stringify(value)
}
