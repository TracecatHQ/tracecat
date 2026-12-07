"use client"

import type { ChangeSetRead, TableSchemaEventRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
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
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { getDisplayName } from "@/lib/auth"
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
            Changes to this table and its columns, newest first. Row values are
            not kept here, so dropped columns cannot be restored from it.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>{open && <SchemaEventList tableId={tableId} />}</DialogBody>
      </DialogContent>
    </Dialog>
  )
}

function SchemaEventList({ tableId }: { tableId: string | undefined }) {
  const workspaceId = useWorkspaceId()
  const {
    events,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useTableSchemaEvents(workspaceId, tableId)
  // People's names need member read access; without it they show as "A user".
  const canReadMembers = useScopeCheck("workspace:member:read")
  const { members } = useWorkspaceMembers(workspaceId, {
    enabled: canReadMembers === true,
  })
  const names = new Map(
    (members ?? []).map((member) => [member.user_id, getDisplayName(member)])
  )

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
            <span className="text-xs text-muted-foreground">
              {describeActor(event.actor, names)} ·{" "}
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
  const columnName = asText(data.column_name)
  const old = asRecord(data.old)
  const next = asRecord(data.new)
  switch (event.type) {
    case "table_created": {
      const count = Array.isArray(data.columns) ? data.columns.length : 0
      return `Created table ${asText(data.name)} with ${count} column${count === 1 ? "" : "s"}`
    }
    case "table_renamed":
      return `Renamed table from ${asText(old.name)} to ${asText(next.name)}`
    case "table_updated":
      return `Changed table settings: ${describeChanges(old, next)}`
    case "table_deleted":
      return `Deleted table ${asText(data.name)}`
    case "column_created":
      return `Added column ${asText(column.name)} (${asText(column.type)})`
    case "column_renamed":
      return `Renamed column ${asText(old.name)} to ${asText(next.name)}`
    case "column_type_changed":
      return `Changed column ${columnName} type from ${asText(old.type)} to ${asText(next.type)}`
    case "column_updated":
      return `Changed column ${columnName}: ${describeChanges(old, next)}`
    case "column_deleted":
      return `Deleted column ${asText(column.name)} (${asText(column.type)}) and its values`
    default:
      return event.type
  }
}

const SETTING_LABELS: Record<string, string> = {
  nullable: "nullable",
  default: "default",
  options: "options",
  is_index: "unique index",
}

function describeChanges(
  old: Record<string, unknown>,
  next: Record<string, unknown>
): string {
  return Object.keys(next)
    .map(
      (key) =>
        `${SETTING_LABELS[key] ?? key} ${formatValue(old[key])} → ${formatValue(next[key])}`
    )
    .join(", ")
}

/** Who made a change: a person, an agent, a service account or Tracecat. */
function describeActor(
  actor: ChangeSetRead | null | undefined,
  names: Map<string, string>
): string {
  if (!actor) {
    return "Unknown"
  }
  let who: string
  switch (actor.actor_type) {
    case "user":
      who = (actor.actor_id && names.get(actor.actor_id)) || "A user"
      break
    case "agent":
      who = actor.actor_name ?? (actor.via === "mcp" ? "MCP client" : "Agent")
      break
    case "service_account":
      who = actor.actor_name ?? "Service account"
      break
    case "system":
      who = "Tracecat"
      break
    default:
      who = "Unknown"
  }
  if (actor.via === "workflow") {
    return `${who} via ${actor.wf_title ?? "a workflow"}`
  }
  return who
}

function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>
  }
  return {}
}

function asText(value: unknown): string {
  return typeof value === "string" ? value : formatValue(value)
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "none"
  }
  if (typeof value === "string") {
    return `"${value}"`
  }
  return JSON.stringify(value)
}
