"use client"

import { type LucideIcon, PencilIcon, PlusIcon, Trash2Icon } from "lucide-react"
import {
  type RowChangeOperation,
  type TableRowChangeRead,
  tablesListRowHistory,
} from "@/client"
import { ChangeActor, OverriddenByBadge } from "@/components/audit/change-actor"
import { HistoryPagesView, HistoryTime } from "@/components/audit/history-pages"
import { InlineDotSeparator } from "@/components/separator"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { useHistoryPages } from "@/hooks/use-history-pages"
import type { User } from "@/lib/auth"
import { formatChangeValue } from "@/lib/change-values"

const PAGE_SIZE = 50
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
  const history = useHistoryPages<TableRowChangeRead>({
    // Under ["rows", tableId], so row writes refresh it.
    queryKey: ["rows", tableId, rowId, "history", workspaceId],
    fetchPage: (cursor) =>
      tablesListRowHistory({
        workspaceId,
        tableId,
        rowId,
        limit: PAGE_SIZE,
        cursor,
      }),
    enabled: Boolean(workspaceId && tableId && rowId),
  })
  return (
    <div className="min-h-0 flex-1 overflow-y-auto pr-2">
      <HistoryPagesView
        history={history}
        empty="No recorded changes. Rows written while history was off, for this table or for the whole deployment, have none."
      >
        <div className="space-y-4">
          {history.items.map((change) => (
            <RowChange key={change.id} change={change} users={history.users} />
          ))}
        </div>
      </HistoryPagesView>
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
  return (
    <div className="space-y-1.5 text-xs">
      <div className="flex flex-wrap items-center gap-1">
        <Icon className="size-3 text-muted-foreground" />
        <ChangeActor actor={change.actor} users={users} />
        <span>{verb}</span>
        <InlineDotSeparator />
        <HistoryTime createdAt={change.created_at} />
        {change.overridden_by && (
          <OverriddenByBadge
            overriddenBy={change.overridden_by}
            users={users}
          />
        )}
      </div>
      {values.length > 0 && (
        <dl className="space-y-1 pl-4">
          {values.map(({ column, before, after }) => (
            <div key={column} className="flex flex-wrap items-baseline gap-1">
              <dt className="font-medium">{column}</dt>
              <dd className="flex min-w-0 flex-wrap items-baseline gap-1 font-mono text-muted-foreground">
                {change.operation === "update" && (
                  <>
                    {/* A concurrent write can leave the previous value
                        unknown; don't show it as empty. */}
                    {change.old === null ? (
                      <span className="italic">previous value unknown</span>
                    ) : (
                      <span className="break-all line-through">
                        {formatChangeValue(before)}
                      </span>
                    )}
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
