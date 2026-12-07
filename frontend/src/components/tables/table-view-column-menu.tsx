"use client"

import {
  ChevronDownIcon,
  CopyIcon,
  DatabaseZapIcon,
  Trash2Icon,
  UnlinkIcon,
} from "lucide-react"
import { useParams } from "next/navigation"
import { useState } from "react"
import { z } from "zod"
import type { TableColumnRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { Spinner } from "@/components/loading/spinner"
import {
  TableSearchColumnDialog,
  TableSearchColumnMenuItem,
} from "@/components/tables/table-search-column-control"
import { useTableSearchContext } from "@/components/tables/table-search-context"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import { toast } from "@/components/ui/use-toast"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { useDeleteColumn, useUpdateColumn } from "@/lib/hooks"
import { SqlTypeCreatableEnum } from "@/lib/tables"
import { useWorkspaceId } from "@/providers/workspace-id"

type TableViewColumnMenuType =
  | "delete"
  | "edit"
  | "set-natural-key"
  | "drop-natural-key"
  | "enable-vector-search"
  | "disable-vector-search"
  | null

export function TableViewColumnMenu({ column }: { column: TableColumnRead }) {
  const canUpdateTable = useScopeCheck("table:update")
  const canDeleteColumn = useScopeCheck("table:delete")
  const params = useParams<{ tableId?: string }>()
  const tableId = params?.tableId
  // A managed table's schema is locked; its rows stay editable.
  const { isManaged } = useManagedResources()
  const schemaLocked = isManaged("table", tableId)
  const [activeType, setActiveType] = useState<TableViewColumnMenuType>(null)
  const onOpenChange = () => setActiveType(null)

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="ghost" className="size-4 p-0 !ring-0">
            <span className="sr-only">Configure column</span>
            <ChevronDownIcon className="size-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent>
          <DropdownMenuItem
            className="py-1 text-xs text-foreground/80"
            onClick={(e) => {
              e.stopPropagation()
              navigator.clipboard.writeText(String(column.id))
            }}
          >
            <CopyIcon className="mr-2 size-3 group-hover/item:text-accent-foreground" />
            Copy ID
          </DropdownMenuItem>
          <DropdownMenuItem
            className="py-1 text-xs text-foreground/80"
            onClick={(e) => {
              e.stopPropagation()
              navigator.clipboard.writeText(String(column.name))
            }}
          >
            <CopyIcon className="mr-2 size-3 group-hover/item:text-accent-foreground" />
            Copy name
          </DropdownMenuItem>
          {canUpdateTable &&
            !schemaLocked &&
            (column.is_index ? (
              <DropdownMenuItem
                className="py-1 text-xs text-foreground/80"
                onClick={(e) => {
                  e.stopPropagation()
                  setActiveType("drop-natural-key")
                }}
              >
                <UnlinkIcon className="mr-2 size-3 group-hover/item:text-accent-foreground" />
                Delete unique index
              </DropdownMenuItem>
            ) : (
              <DropdownMenuItem
                className="py-1 text-xs text-foreground/80"
                onClick={(e) => {
                  e.stopPropagation()
                  setActiveType("set-natural-key")
                }}
              >
                <DatabaseZapIcon className="mr-2 size-3 group-hover/item:text-accent-foreground" />
                Create unique index
              </DropdownMenuItem>
            ))}
          {!schemaLocked && (
            <TableSearchColumnMenuItem
              column={column}
              onSelectAction={(enabled) =>
                setActiveType(
                  enabled ? "enable-vector-search" : "disable-vector-search"
                )
              }
            />
          )}
          {canDeleteColumn && !schemaLocked && (
            <DropdownMenuItem
              className="py-1 text-xs text-destructive"
              onClick={(e) => {
                e.stopPropagation()
                setActiveType("delete")
              }}
            >
              <Trash2Icon className="mr-2 size-3 group-hover/item:text-destructive" />
              Delete
            </DropdownMenuItem>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      <TableColumnDeleteDialog
        tableId={tableId}
        column={column}
        open={activeType === "delete"}
        onOpenChange={onOpenChange}
      />
      <TableColumnIndexDialog
        tableId={tableId}
        column={column}
        open={activeType === "set-natural-key"}
        onOpenChange={onOpenChange}
      />
      <TableColumnDropIndexDialog
        tableId={tableId}
        column={column}
        open={activeType === "drop-natural-key"}
        onOpenChange={onOpenChange}
      />
      <TableSearchColumnDialog
        column={column}
        enabled
        open={activeType === "enable-vector-search"}
        onOpenChange={onOpenChange}
      />
      <TableSearchColumnDialog
        column={column}
        enabled={false}
        open={activeType === "disable-vector-search"}
        onOpenChange={onOpenChange}
      />
    </>
  )
}

function TableColumnDeleteDialog({
  tableId,
  column,
  open,
  onOpenChange,
}: {
  tableId?: string
  column: TableColumnRead
  open: boolean
  onOpenChange: () => void
}) {
  const workspaceId = useWorkspaceId()
  const { deleteColumn } = useDeleteColumn()
  const search = useTableSearchContext()
  const selected = search?.configuration.data?.selected_column_ids?.includes(
    column.id
  )
  const [confirmName, setConfirmName] = useState("")

  if (!tableId || !workspaceId) {
    return null
  }

  const handleDeleteColumn = async () => {
    if (confirmName !== column.name) {
      toast({
        title: "Column name does not match",
        description: "Please type the exact column name to confirm deletion",
      })
      return
    }

    try {
      await deleteColumn({
        tableId,
        workspaceId,
        columnId: column.id,
      })
      onOpenChange()
    } catch (error) {
      console.error(error)
    }
  }

  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete column permanently</AlertDialogTitle>
          <AlertDialogDescription>
            To confirm deletion, type the column name <b>{column.name}</b>{" "}
            below. This action cannot be undone.
            <span className="mt-2 block">
              Every value in this column is deleted. The table&apos;s history
              records that the column was dropped, but does not keep its values.
            </span>
            {selected && (
              <span className="mt-2 block">
                This column is included in semantic search. Deleting it removes
                it from search and rebuilds any remaining selected columns.
              </span>
            )}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="my-4">
          <Input
            placeholder={`Type "${column.name}" to confirm`}
            value={confirmName}
            onChange={(e) => setConfirmName(e.target.value)}
          />
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            onClick={handleDeleteColumn}
            variant="destructive"
            disabled={confirmName !== column.name}
          >
            Delete
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

const _updateColumnSchema = z.object({
  name: z
    .string()
    .min(1, { message: "Name must be at least 1 character" })
    .max(255, { message: "Name must be less than 255 characters" })
    .regex(/^[a-zA-Z0-9_]+$/, {
      message: "Name must contain only letters, numbers, and underscores",
    }),
  type: z.enum(SqlTypeCreatableEnum),
  nullable: z.boolean(),
})

function TableColumnIndexDialog({
  tableId,
  column,
  open,
  onOpenChange,
}: {
  tableId?: string
  column: TableColumnRead
  open: boolean
  onOpenChange: () => void
}) {
  const workspaceId = useWorkspaceId()
  const { updateColumn, updateColumnIsPending } = useUpdateColumn()

  if (!tableId || !workspaceId) {
    return null
  }

  if (column.is_index) {
    return (
      <AlertDialog open={open} onOpenChange={onOpenChange}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              Column is already a unique index
            </AlertDialogTitle>
            <AlertDialogDescription>
              Column <b>{column.name}</b> is already a unique index.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Close</AlertDialogCancel>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    )
  }

  const handleSetIndex = async () => {
    try {
      const updates = {
        is_index: true,
      }

      await updateColumn({
        tableId,
        columnId: column.id,
        workspaceId,
        requestBody: updates,
      })

      toast({
        title: "Created unique index",
        description: "Column is now a unique index.",
      })

      onOpenChange()
    } catch (error) {
      console.error("Error creating unique index:", error)
    }
  }

  return (
    <AlertDialog
      open={open}
      onOpenChange={() => {
        if (!updateColumnIsPending) {
          onOpenChange()
        }
      }}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Create unique index</AlertDialogTitle>
          <AlertDialogDescription>
            Are you sure you want to make column <b>{column.name}</b> a unique
            index? This enables upsert operations on the table.
            <br />
            <br />
            <strong>Requirements:</strong>
            <ul className="mt-2 list-disc pl-5 text-xs">
              <li>All values in the column must be unique</li>
              <li>Only one unique index is allowed per table</li>
            </ul>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={updateColumnIsPending}>
            Cancel
          </AlertDialogCancel>
          <AlertDialogAction
            onClick={handleSetIndex}
            disabled={updateColumnIsPending}
          >
            {updateColumnIsPending ? (
              <>
                <Spinner />
                Creating...
              </>
            ) : (
              <>
                <DatabaseZapIcon className="mr-2 size-4" />
                Create unique index
              </>
            )}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

function TableColumnDropIndexDialog({
  tableId,
  column,
  open,
  onOpenChange,
}: {
  tableId?: string
  column: TableColumnRead
  open: boolean
  onOpenChange: () => void
}) {
  const workspaceId = useWorkspaceId()
  const { updateColumn, updateColumnIsPending } = useUpdateColumn()

  if (!tableId || !workspaceId) {
    return null
  }

  const handleDropIndex = async () => {
    try {
      await updateColumn({
        tableId,
        columnId: column.id,
        workspaceId,
        requestBody: { is_index: false },
      })

      toast({
        title: "Removed unique index",
        description: "Column is no longer a unique index.",
      })

      onOpenChange()
    } catch (error) {
      console.error("Error removing unique index:", error)
    }
  }

  return (
    <AlertDialog
      open={open}
      onOpenChange={() => {
        if (!updateColumnIsPending) {
          onOpenChange()
        }
      }}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete unique index</AlertDialogTitle>
          <AlertDialogDescription>
            Are you sure you want to remove the unique index from column{" "}
            <b>{column.name}</b>?
            <br />
            <br />
            Upsert operations that rely on this column as the conflict key will
            stop working until a new unique index is created on another column.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={updateColumnIsPending}>
            Cancel
          </AlertDialogCancel>
          <AlertDialogAction
            onClick={handleDropIndex}
            disabled={updateColumnIsPending}
            variant="destructive"
          >
            {updateColumnIsPending ? (
              <>
                <Spinner />
                Removing...
              </>
            ) : (
              <>
                <UnlinkIcon className="mr-2 size-4" />
                Delete unique index
              </>
            )}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
