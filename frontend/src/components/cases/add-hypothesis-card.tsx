"use client"

import { Plus } from "lucide-react"
import { useState } from "react"
import { HypothesisCardDialog } from "@/components/cases/hypothesis-card-dialog"
import { Button } from "@/components/ui/button"

/** Header button that opens the dialog to create a custom known hypothesis. */
export function AddHypothesisCard() {
  const [dialogOpen, setDialogOpen] = useState(false)
  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 bg-background"
        onClick={() => setDialogOpen(true)}
      >
        <Plus className="mr-1 h-3.5 w-3.5" />
        Create hypothesis
      </Button>
      <HypothesisCardDialog open={dialogOpen} onOpenChange={setDialogOpen} />
    </>
  )
}
