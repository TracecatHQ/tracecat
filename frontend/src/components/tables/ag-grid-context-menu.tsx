"use client"

import type { GridApi } from "ag-grid-community"
import { CopyIcon, HistoryIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { useParams } from "next/navigation"
import { type MouseEvent, type ReactNode, useState } from "react"
import type { TableColumnRead, TableRowRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { GridRowMenuProvider } from "@/components/tables/ag-grid-row-actions"
import { TableInsertRowDialog } from "@/components/tables/table-insert-row-dialog"
import { TableRowHistorySheet } from "@/components/tables/table-row-history-sheet"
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
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuTrigger,
} from "@/components/ui/context-menu"
import {
  RowMenuContextItems,
  RowMenuItem,
  RowMenuSeparator,
} from "@/components/ui/row-menu"
import { useDeleteRow } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

interface AgGridContextMenuProps {
  children: ReactNode
  gridApi: GridApi<TableRowRead> | null
  columns: TableColumnRead[]
}

export function AgGridContextMenu({
  children,
  gridApi,
  columns,
}: AgGridContextMenuProps) {
  const canModifyTable = useScopeCheck("table:delete")
  const routeParams = useParams<{ tableId?: string }>()
  const tableId = routeParams?.tableId
  const workspaceId = useWorkspaceId()
  const { deleteRow } = useDeleteRow()
  const [deleteDialogRow, setDeleteDialogRow] = useState<TableRowRead | null>(
    null
  )
  const [insertDialogOpen, setInsertDialogOpen] = useState(false)
  const [historyRowId, setHistoryRowId] = useState<string | null>(null)
  const [menuTarget, setMenuTarget] = useState<{
    row: TableRowRead
    column: string | null
  } | null>(null)

  function clipboardValue(value: unknown) {
    if (value === null || value === undefined) return ""
    if (typeof value === "object") return JSON.stringify(value)
    return String(value)
  }

  function handleContextMenu(event: MouseEvent) {
    const target = event.target
    if (
      !(target instanceof Element) ||
      !event.currentTarget.contains(target) ||
      target.closest(".ag-cell-inline-editing, .ag-popup-editor")
    ) {
      event.preventDefault()
      return
    }
    const rowId = target.closest(".ag-row")?.getAttribute("row-id")
    const row = rowId ? gridApi?.getRowNode(rowId)?.data : undefined
    if (!row) {
      event.preventDefault()
      return
    }
    const column = target.closest(".ag-cell")?.getAttribute("col-id") ?? null
    setMenuTarget({
      row,
      column: columns.some(({ name }) => name === column) ? column : null,
    })
  }

  function renderRowItems(row: TableRowRead, column?: string | null) {
    return (
      <>
        {column && (
          <RowMenuItem
            onSelect={() =>
              navigator.clipboard.writeText(clipboardValue(row[column]))
            }
          >
            <CopyIcon className="mr-2 size-3" />
            Copy cell value
          </RowMenuItem>
        )}
        <RowMenuItem
          onSelect={() =>
            navigator.clipboard.writeText(
              columns.map(({ name }) => clipboardValue(row[name])).join("\t")
            )
          }
        >
          <CopyIcon className="mr-2 size-3" />
          Copy row as TSV
        </RowMenuItem>
        <RowMenuItem onSelect={() => navigator.clipboard.writeText(row.id)}>
          <CopyIcon className="mr-2 size-3" />
          Copy row ID
        </RowMenuItem>
        {tableId && (
          <RowMenuItem onSelect={() => setHistoryRowId(row.id)}>
            <HistoryIcon className="mr-2 size-3" />
            View history
          </RowMenuItem>
        )}
        {canModifyTable && (
          <>
            <RowMenuSeparator />
            <RowMenuItem onSelect={() => setInsertDialogOpen(true)}>
              <PlusIcon className="mr-2 size-3" />
              Insert row
            </RowMenuItem>
            <RowMenuItem
              className="text-destructive"
              onSelect={() => setDeleteDialogRow(row)}
            >
              <Trash2Icon className="mr-2 size-3" />
              Delete row
            </RowMenuItem>
          </>
        )}
      </>
    )
  }

  const handleDeleteRow = async () => {
    if (!deleteDialogRow || !tableId || !workspaceId) return
    try {
      await deleteRow({
        tableId,
        workspaceId,
        rowId: deleteDialogRow.id,
      })
    } catch (error) {
      console.error(error)
    }
    setDeleteDialogRow(null)
  }

  return (
    <>
      <GridRowMenuProvider value={renderRowItems}>
        <ContextMenu modal={false}>
          <ContextMenuTrigger asChild onContextMenu={handleContextMenu}>
            {children}
          </ContextMenuTrigger>
          {menuTarget && (
            <ContextMenuContent className="w-52">
              <RowMenuContextItems>
                {renderRowItems(menuTarget.row, menuTarget.column)}
              </RowMenuContextItems>
            </ContextMenuContent>
          )}
        </ContextMenu>
      </GridRowMenuProvider>

      <AlertDialog
        open={!!deleteDialogRow}
        onOpenChange={() => setDeleteDialogRow(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete row</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete this row from the table? This
              action cannot be undone.
            </AlertDialogDescription>
            {deleteDialogRow && (
              <AlertDialogDescription>
                Row ID: {deleteDialogRow.id}
              </AlertDialogDescription>
            )}
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={handleDeleteRow}>
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {insertDialogOpen && (
        <TableInsertRowDialog
          open={insertDialogOpen}
          onOpenChange={setInsertDialogOpen}
        />
      )}

      {tableId && workspaceId && historyRowId && (
        <TableRowHistorySheet
          workspaceId={workspaceId}
          tableId={tableId}
          rowId={historyRowId}
          open
          onOpenChange={(open) => {
            if (!open) setHistoryRowId(null)
          }}
        />
      )}
    </>
  )
}
