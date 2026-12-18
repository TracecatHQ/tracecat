"use client"

import { useState } from "react"
import { BulkActionsPalette } from "@/components/command-palette/bulk-actions-palette"
import { ConfirmDestructiveDialog } from "@/components/confirm-destructive-dialog"
import { ListSelectionCheckbox } from "@/components/page-toolbar"
import { toast } from "@/components/ui/use-toast"

/** Selection controls for a list whose existing delete operation applies per item. */
export function useBulkDeleteSelection({
  noun,
  eligibleIds,
  remove,
}: {
  noun: string
  eligibleIds: string[]
  remove: (id: string) => Promise<unknown>
}) {
  const [selection, setSelection] = useState<Set<string>>(new Set())
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const selectedIds = eligibleIds.filter((id) => selection.has(id))
  const count = selectedIds.length
  let allSelected: boolean | "indeterminate" = count === eligibleIds.length
  if (!allSelected && count > 0) allSelected = "indeterminate"

  return {
    rowCheckbox(id: string | null, label: string) {
      if (!eligibleIds.length) return null
      return id && eligibleIds.includes(id) ? (
        <ListSelectionCheckbox
          aria-label={`Select ${label}`}
          checked={selection.has(id)}
          disabled={busy}
          onClick={(event) => event.stopPropagation()}
          onCheckedChange={(checked) =>
            setSelection((previous) => {
              const next = new Set(previous)
              if (checked === true) next.add(id)
              else next.delete(id)
              return next
            })
          }
        />
      ) : (
        <ListSelectionCheckbox />
      )
    },
    toolbar:
      eligibleIds.length > 0
        ? {
            selectAll: (
              <ListSelectionCheckbox
                aria-label={`Select all visible ${noun}s`}
                checked={allSelected}
                disabled={busy}
                onCheckedChange={(checked) =>
                  setSelection(new Set(checked ? eligibleIds : []))
                }
              />
            ),
            actions:
              count > 0 ? (
                <BulkActionsPalette
                  count={count}
                  clear={() => setSelection(new Set())}
                  busy={busy}
                  actions={[
                    {
                      label: `Delete selected ${noun}s`,
                      destructive: true,
                      run: () => setConfirmOpen(true),
                    },
                  ]}
                />
              ) : null,
          }
        : undefined,
    dialog: confirmOpen && count > 0 && (
      <ConfirmDestructiveDialog
        open={confirmOpen && count > 0}
        onOpenChange={setConfirmOpen}
        title={`Delete selected ${noun}s`}
        description={`Permanently delete ${count} selected ${noun}${count === 1 ? "" : "s"}? This cannot be undone.`}
        confirmPhrase="delete"
        isPending={busy}
        onConfirm={async () => {
          setBusy(true)
          const failed: string[] = []
          for (const id of selectedIds) {
            try {
              await remove(id)
            } catch {
              failed.push(id)
            }
          }
          setSelection(new Set(failed))
          setBusy(false)
          setConfirmOpen(false)
          if (failed.length) {
            toast({
              title: `Could not delete ${failed.length} of ${count} selected ${noun}s`,
              variant: "destructive",
            })
          }
        }}
      />
    ),
  }
}
