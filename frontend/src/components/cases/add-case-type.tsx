"use client"

import { Plus } from "lucide-react"
import { useState } from "react"
import { CaseTypeDialog } from "@/components/cases/case-type-dialog"
import { Button } from "@/components/ui/button"

/** Header button that opens the create case type dialog. */
export function AddCaseType() {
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
        Create case type
      </Button>
      <CaseTypeDialog open={dialogOpen} onOpenChange={setDialogOpen} />
    </>
  )
}
