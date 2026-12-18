"use client"

import { Copy, FolderKanban, Trash2 } from "lucide-react"
import type { TableReadMinimal } from "@/client"
import { RowMenuGroup, RowMenuItem } from "@/components/ui/row-menu"
import { toast } from "@/components/ui/use-toast"
import { useManagedResources } from "@/hooks/use-managed-resources"

export function TableActions({
  table,
  onDeleteClick,
  onMoveClick,
}: {
  table: TableReadMinimal
  onDeleteClick: (table: TableReadMinimal) => void
  onMoveClick?: (table: TableReadMinimal) => void
}) {
  // Managed tables cannot be moved or deleted.
  const { isManaged } = useManagedResources()
  const isLocked = isManaged("table", table.id)
  return (
    <RowMenuGroup>
      <RowMenuItem
        className="text-xs"
        onClick={(e) => {
          e.stopPropagation() // Prevent row click
          navigator.clipboard.writeText(table.id)
          toast({
            title: "Table ID copied",
            description: table.id,
          })
        }}
      >
        <Copy className="mr-2 h-3 w-3" />
        Copy table ID
      </RowMenuItem>
      {onMoveClick ? (
        <RowMenuItem
          className="text-xs"
          disabled={isLocked}
          onClick={(e) => {
            e.stopPropagation()
            onMoveClick(table)
          }}
        >
          <FolderKanban className="mr-2 h-3 w-3" />
          Move to folder
        </RowMenuItem>
      ) : null}
      <RowMenuItem
        className="text-xs text-destructive focus:text-destructive"
        disabled={isLocked}
        onClick={(e) => {
          e.stopPropagation() // Prevent row click
          onDeleteClick(table)
        }}
      >
        <Trash2 className="mr-2 h-3 w-3" />
        Delete
      </RowMenuItem>
    </RowMenuGroup>
  )
}
