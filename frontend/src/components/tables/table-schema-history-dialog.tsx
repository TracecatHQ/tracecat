"use client"

import {
  type TableSchemaChange,
  type TableSchemaEventRead,
  tablesListTableSchemaEvents,
} from "@/client"
import { ChangeActor } from "@/components/audit/change-actor"
import { HistoryPagesView, HistoryTime } from "@/components/audit/history-pages"
import { InlineDotSeparator } from "@/components/separator"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { useHistoryPages } from "@/hooks/use-history-pages"
import { formatChangeValue } from "@/lib/change-values"
import { useWorkspaceId } from "@/providers/workspace-id"

const PAGE_SIZE = 50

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
  const history = useHistoryPages<TableSchemaEventRead>({
    // Table changes invalidate ["tables", workspaceId], and column changes
    // invalidate this key directly (invalidateTableDetailQuery).
    queryKey: ["tables", workspaceId, tableId, "schema-events"],
    fetchPage: (cursor) =>
      tablesListTableSchemaEvents({
        workspaceId,
        tableId,
        limit: PAGE_SIZE,
        cursor,
      }),
    enabled: Boolean(workspaceId && tableId),
  })
  return (
    <HistoryPagesView history={history} empty="No schema changes yet.">
      <ul className="flex flex-col divide-y">
        {history.items.map((event) => (
          <li key={event.id} className="flex flex-col gap-0.5 py-2 text-sm">
            <span>{describeEvent(event)}</span>
            <span className="flex flex-wrap items-center gap-1 text-xs">
              <ChangeActor actor={event.actor} users={history.users} />
              <InlineDotSeparator />
              <HistoryTime createdAt={event.created_at} />
            </span>
          </li>
        ))}
      </ul>
    </HistoryPagesView>
  )
}

/** One line saying what a schema event changed. */
function describeEvent({ type, data }: TableSchemaEventRead): string {
  if ("columns" in data) {
    if (type === "table_deleted") {
      return `Deleted table ${data.name}`
    }
    const count = data.columns.length
    return `Created table ${data.name} with ${count} column${count === 1 ? "" : "s"}`
  }
  if ("column" in data) {
    const { name, type: columnType } = data.column
    const verb = type === "column_deleted" ? "Deleted" : "Added"
    return `${verb} column ${name} (${columnType})`
  }
  const changes = describeChanges(data)
  return data.column_name
    ? `Changed column ${data.column_name}: ${changes}`
    : `Changed table: ${changes}`
}

/** Settings shown under another name; the rest show their key. */
const SETTING_LABELS: Record<string, string> = {
  is_index: "unique index",
  audit_enabled: "row history setting",
}

/** Each changed setting as "label old → new". */
function describeChanges({ old, new: next }: TableSchemaChange): string {
  return Object.keys(next)
    .map(
      (key) =>
        `${SETTING_LABELS[key] ?? key} ${formatChangeValue(old[key])} → ${formatChangeValue(next[key])}`
    )
    .join(", ")
}
