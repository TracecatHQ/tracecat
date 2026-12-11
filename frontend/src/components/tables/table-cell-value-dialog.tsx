"use client"

import {
  TABLE_PANEL_TITLES,
  type TablePanelMode,
  useTablePanel,
} from "@/components/tables/table-panel-context"
import { TableSidePanelContent } from "@/components/tables/table-side-panel"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  type DialogPanelSize,
  DialogTitle,
  isCodeEditorPanelEscape,
  nonDismissableDialogProps,
} from "@/components/ui/dialog"

interface DialogShape {
  size: DialogPanelSize
  widthClass: string
}

/**
 * Dialog size per value kind: read-only text reads at prose width, while the
 * rich-text toolbar and JSON with its gutters need the room.
 */
const DIALOG_SHAPE_BY_MODE: Record<TablePanelMode, DialogShape> = {
  "view-text": { size: "md", widthClass: "max-w-xl" },
  "edit-text": { size: "lg", widthClass: "max-w-3xl" },
  "view-json": { size: "lg", widthClass: "max-w-3xl" },
  "edit-json": { size: "lg", widthClass: "max-w-3xl" },
}

/**
 * Opens the long text or JSON value a grid cell's hover button asked for in a
 * dialog sized to the value kind. Headed by the cell's column, with the mode
 * underneath. Escape that closes a code editor panel stays the editor's. Mount once under the grid's `TablePanelProvider`.
 */
export function TableCellValueDialog() {
  const { panelOpen, panelContent, closePanel } = useTablePanel()
  const mode = panelContent?.mode ?? "view-text"
  const modeTitle = TABLE_PANEL_TITLES[mode]
  const isEditMode = mode === "edit-text" || mode === "edit-json"

  return (
    <Dialog
      open={panelOpen && panelContent !== null}
      onOpenChange={(open) => {
        if (!open) closePanel()
      }}
    >
      <DialogContent
        size={DIALOG_SHAPE_BY_MODE[mode].size}
        className={DIALOG_SHAPE_BY_MODE[mode].widthClass}
        // An editor holds a draft, so only its close button, Escape or Save
        // ends it.
        {...(isEditMode
          ? nonDismissableDialogProps
          : {
              onEscapeKeyDown: (event: KeyboardEvent) => {
                if (isCodeEditorPanelEscape(event)) event.preventDefault()
              },
            })}
      >
        <DialogHeader>
          <DialogTitle className="truncate">
            {panelContent?.title ?? modeTitle}
          </DialogTitle>
          <DialogDescription>
            {panelContent?.title ? modeTitle : "Cell value"}
          </DialogDescription>
        </DialogHeader>
        <TableSidePanelContent variant="dialog" />
      </DialogContent>
    </Dialog>
  )
}
