"use client"

import { Plus } from "lucide-react"
import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { KnowledgeEntryDialog } from "@/components/cases/knowledge-entry-dialog"
import { Button } from "@/components/ui/button"

/** Header button that opens the dialog to create a custom knowledge entry. */
export function AddKnowledgeEntry() {
  const [dialogOpen, setDialogOpen] = useState(false)
  const canCreate = useScopeCheck("knowledge:create")
  if (!canCreate) {
    return null
  }
  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 bg-background"
        onClick={() => setDialogOpen(true)}
      >
        <Plus className="mr-1 h-3.5 w-3.5" />
        Create entry
      </Button>
      <KnowledgeEntryDialog open={dialogOpen} onOpenChange={setDialogOpen} />
    </>
  )
}
