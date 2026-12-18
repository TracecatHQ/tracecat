"use client"

import {
  BetweenHorizonalStartIcon,
  BetweenVerticalStartIcon,
  ChevronDownIcon,
  FileDownIcon,
  FileUpIcon,
  HistoryIcon,
  Loader2,
} from "lucide-react"
import { useParams } from "next/navigation"
import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { BulkActionsPalette } from "@/components/command-palette/bulk-actions-palette"
import {
  type BulkRowDialog,
  TableBulkRowDialogs,
  useSelectedRowActions,
} from "@/components/tables/ag-grid-bulk-actions"
import { TableImportCsvDialog } from "@/components/tables/table-import-csv-dialog"
import { TableInsertColumnDialog } from "@/components/tables/table-insert-column-dialog"
import { TableInsertRowDialog } from "@/components/tables/table-insert-row-dialog"
import { TableSchemaHistoryDialog } from "@/components/tables/table-schema-history-dialog"
import { useTableSelection } from "@/components/tables/table-selection-context"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { useTableCsvExport } from "@/hooks/use-table-csv-export"
import { useGetTable, useUpdateTable } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

type DialogType = "row" | "column" | "csv" | "history" | null

const ITEM_ICON_CLASS = "size-4 text-foreground/80"

export function TableActionsButton() {
  const [activeDialog, setActiveDialog] = useState<DialogType>(null)
  const params = useParams<{ tableId?: string }>()
  const tableId = params?.tableId
  // A managed table keeps row inserts but not new columns. Stay locked until
  // the managed lookup settles so a managed table never offers the action.
  const { isManaged, isLoading: managedLoading } = useManagedResources()
  const schemaLocked = managedLoading || isManaged("table", tableId)
  const { exportCsv, isExporting } = useTableCsvExport(tableId)
  const { selectedCount, canEdit, canDelete } = useSelectedRowActions()
  const { gridApi } = useTableSelection()
  const [rowDialog, setRowDialog] = useState<BulkRowDialog>(null)
  const workspaceId = useWorkspaceId()
  // The toggle shows the table's current setting, so it needs to read it too.
  const canReadTable = useScopeCheck("table:read") === true
  const canUpdateTable = useScopeCheck("table:update") === true
  const canToggleAudit = canReadTable && canUpdateTable
  const { table } = useGetTable(
    { tableId: tableId ?? "", workspaceId },
    { enabled: Boolean(tableId) && canReadTable }
  )
  const { updateTable, updateTableIsPending } = useUpdateTable()
  const auditEnabled = table?.audit_enabled ?? true

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="outline" size="sm" className="h-7 bg-background">
            Actions
            <ChevronDownIcon className="ml-1 h-3.5 w-3.5" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-44">
          <DropdownMenuGroup>
            <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
              Insert
            </DropdownMenuLabel>
            <DropdownMenuItem
              className="gap-2"
              onSelect={() => setActiveDialog("row")}
            >
              <BetweenHorizonalStartIcon className={ITEM_ICON_CLASS} />
              Row
            </DropdownMenuItem>
            <DropdownMenuItem
              className="gap-2"
              disabled={schemaLocked}
              onSelect={() => setActiveDialog("column")}
            >
              <BetweenVerticalStartIcon className={ITEM_ICON_CLASS} />
              Column
            </DropdownMenuItem>
          </DropdownMenuGroup>
          <DropdownMenuSeparator />
          <DropdownMenuGroup>
            <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
              CSV
            </DropdownMenuLabel>
            <DropdownMenuItem
              className="gap-2"
              onSelect={() => setActiveDialog("csv")}
            >
              <FileUpIcon className={ITEM_ICON_CLASS} />
              Import rows
            </DropdownMenuItem>
            <DropdownMenuItem
              className="gap-2"
              disabled={!tableId || isExporting}
              onSelect={() => void exportCsv()}
            >
              {isExporting ? (
                <Loader2 className={`${ITEM_ICON_CLASS} animate-spin`} />
              ) : (
                <FileDownIcon className={ITEM_ICON_CLASS} />
              )}
              Export table
            </DropdownMenuItem>
          </DropdownMenuGroup>
          {canReadTable && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className="gap-2"
                disabled={!tableId}
                onSelect={() => setActiveDialog("history")}
              >
                <HistoryIcon className={ITEM_ICON_CLASS} />
                Schema history
              </DropdownMenuItem>
            </>
          )}
          {canToggleAudit && tableId && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuGroup>
                <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
                  Settings
                </DropdownMenuLabel>
                <DropdownMenuCheckboxItem
                  className="gap-2"
                  checked={auditEnabled}
                  disabled={!table || schemaLocked || updateTableIsPending}
                  onSelect={(event) => event.preventDefault()}
                  onCheckedChange={(checked) =>
                    // A failure is toasted by the mutation.
                    updateTable({
                      tableId,
                      workspaceId,
                      requestBody: { audit_enabled: checked },
                    }).catch(console.error)
                  }
                >
                  <HistoryIcon className={ITEM_ICON_CLASS} />
                  <span className="flex flex-col">
                    <span>Record row history</span>
                    {/* The table's own setting: an operator can still turn
                        history off for every table. */}
                    <span className="text-xs text-muted-foreground">
                      For this table, if on for the deployment
                    </span>
                  </span>
                </DropdownMenuCheckboxItem>
              </DropdownMenuGroup>
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>

      <TableInsertRowDialog
        open={activeDialog === "row"}
        onOpenChange={() => setActiveDialog(null)}
      />

      <TableInsertColumnDialog
        open={activeDialog === "column" && !schemaLocked}
        onOpenChange={() => setActiveDialog(null)}
      />

      <BulkActionsPalette
        count={selectedCount}
        clear={() => gridApi?.deselectAll()}
        actions={[
          ...(canEdit
            ? [{ label: "Edit rows", run: () => setRowDialog("edit") }]
            : []),
          ...(canDelete
            ? [
                {
                  label: "Delete rows",
                  destructive: true,
                  run: () => setRowDialog("delete"),
                },
              ]
            : []),
        ]}
      />
      <TableBulkRowDialogs dialog={rowDialog} onDialogChange={setRowDialog} />

      <TableImportCsvDialog
        open={activeDialog === "csv"}
        onOpenChange={() => setActiveDialog(null)}
      />

      <TableSchemaHistoryDialog
        tableId={tableId}
        open={activeDialog === "history"}
        onOpenChange={() => setActiveDialog(null)}
      />
    </>
  )
}
