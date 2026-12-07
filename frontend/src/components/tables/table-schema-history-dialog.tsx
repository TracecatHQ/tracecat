"use client"

import { useMemo } from "react"
import type { TableSchemaEventRead } from "@/client"
import { ChangeActor, usersById } from "@/components/audit/change-actor"
import { Spinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { useTableSchemaEvents } from "@/hooks/use-table-schema-events"
import { formatChangeValue } from "@/lib/change-values"
import { formatRelative } from "@/lib/time"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Lists a table's schema changes, newest first, with who made each. Data is
 * only fetched while the dialog is open.
 */
export function TableSchemaHistoryDialog({
  tableId,
  open,
  onOpenChange,
}: {
  tableId: string | undefined
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>Schema history</DialogTitle>
          <DialogDescription>
            Changes to this table and its columns, newest first. Dropping a
            column deletes its current values; values already in row history
            stay there until retention removes them.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          {open && tableId && <SchemaEventList tableId={tableId} />}
        </DialogBody>
      </DialogContent>
    </Dialog>
  )
}

function SchemaEventList({ tableId }: { tableId: string }) {
  const workspaceId = useWorkspaceId()
  const {
    items: events,
    users,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useTableSchemaEvents({ workspaceId, tableId })
  const userMap = useMemo(() => usersById(users), [users])

  if (isLoading) {
    return (
      <div className="flex justify-center py-6">
        <Spinner />
      </div>
    )
  }
  if (error) {
    return (
      <p className="text-sm text-muted-foreground">
        Could not load the schema history.
      </p>
    )
  }
  if (events.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">No schema changes yet.</p>
    )
  }
  return (
    <div className="flex flex-col gap-3">
      <ul className="flex flex-col divide-y">
        {events.map((event) => (
          <li key={event.id} className="flex flex-col gap-0.5 py-2 text-sm">
            <span>{describeEvent(event)}</span>
            <span className="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
              <ChangeActor actor={event.actor} users={userMap} />
              <span>·</span>
              <time
                dateTime={event.created_at}
                title={new Date(event.created_at).toLocaleString()}
              >
                {formatRelative(event.created_at)}
              </time>
            </span>
          </li>
        ))}
      </ul>
      {hasNextPage && (
        <Button
          size="sm"
          variant="outline"
          className="self-center"
          disabled={isFetchingNextPage}
          onClick={fetchNextPage}
        >
          {isFetchingNextPage ? "Loading..." : "Load more"}
        </Button>
      )}
    </div>
  )
}

/** One line saying what a schema event changed. */
function describeEvent(event: TableSchemaEventRead): string {
  const { data } = event
  const column = asRecord(data.column)
  switch (event.type) {
    case "table_created": {
      const count = Array.isArray(data.columns) ? data.columns.length : 0
      return `Created table ${formatChangeValue(data.name)} with ${count} column${count === 1 ? "" : "s"}`
    }
    case "table_updated":
      return `Changed table: ${describeChanges(data)}`
    case "table_deleted":
      return `Deleted table ${formatChangeValue(data.name)}`
    case "column_created":
      return `Added column ${formatChangeValue(column.name)} (${formatChangeValue(column.type)})`
    case "column_updated":
      return `Changed column ${formatChangeValue(data.column_name)}: ${describeChanges(data)}`
    case "column_deleted":
      return `Deleted column ${formatChangeValue(column.name)} (${formatChangeValue(column.type)})`
    default:
      return event.type
  }
}

const SETTING_LABELS: Record<string, string> = {
  name: "name",
  type: "type",
  nullable: "nullable",
  default: "default",
  options: "options",
  is_index: "unique index",
  audit_enabled: "audit history",
}

/** Each changed setting as "label old → new". */
function describeChanges(data: TableSchemaEventRead["data"]): string {
  const old = asRecord(data.old)
  const next = asRecord(data.new)
  return Object.keys(next)
    .map(
      (key) =>
        `${SETTING_LABELS[key] ?? key} ${formatChangeValue(old[key])} → ${formatChangeValue(next[key])}`
    )
    .join(", ")
}

function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>
  }
  return {}
}
