"use client"

import { Plus } from "lucide-react"
import { useState } from "react"
import { CaseTypeSheet } from "@/components/cases/case-type-sheet"
import { Button } from "@/components/ui/button"

/** Header button that opens the create case type panel. */
export function AddCaseType() {
  const [sheetOpen, setSheetOpen] = useState(false)

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 bg-background"
        onClick={() => setSheetOpen(true)}
      >
        <Plus className="mr-1 h-3.5 w-3.5" />
        Create case type
      </Button>
      <CaseTypeSheet open={sheetOpen} onOpenChange={setSheetOpen} />
    </>
  )
}
