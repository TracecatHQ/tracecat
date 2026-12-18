"use client"

import type { ColDef } from "ag-grid-community"
import type { CustomCellRendererProps } from "ag-grid-react"
import { createContext, type ReactNode, useContext } from "react"
import type { TableRowRead } from "@/client"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
} from "@/components/ui/row-menu"

const GridRowMenuContext = createContext<
  ((row: TableRowRead) => ReactNode) | null
>(null)

/** Supplies one menu item definition to all rendered grid rows. */
export const GridRowMenuProvider = GridRowMenuContext.Provider

function AgGridRowActions({ data }: CustomCellRendererProps<TableRowRead>) {
  const renderItems = useContext(GridRowMenuContext)
  const items = data ? renderItems?.(data) : null
  if (!items) return null

  return (
    <div className="flex h-full items-center justify-center">
      <RowMenu modal={false}>
        <RowMenuButton label="Open row actions" />
        <RowMenuContent className="w-52">{items}</RowMenuContent>
      </RowMenu>
    </div>
  )
}

/** Fixed overflow-action column for the right edge of a row grid. */
export const GRID_ROW_ACTIONS_COLUMN: ColDef<TableRowRead> = {
  colId: "actions",
  headerName: "",
  width: 44,
  pinned: "right",
  lockPinned: true,
  lockPosition: "right",
  sortable: false,
  resizable: false,
  suppressMovable: true,
  suppressSizeToFit: true,
  cellRenderer: AgGridRowActions,
  cellRendererParams: { suppressMouseEventHandling: () => true },
}
