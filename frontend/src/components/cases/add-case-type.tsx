"use client"

import { Plus } from "lucide-react"
import { useState } from "react"
import { CaseTypeDialog } from "@/components/cases/case-type-dialog"
import { Button } from "@/components/ui/button"
import { useEntitlements } from "@/hooks/use-entitlements"

/** Header button that opens the create case type dialog. */
export function AddCaseType() {
  const [dialogOpen, setDialogOpen] = useState(false)
  const { hasEntitlement, isLoading } = useEntitlements()

  if (isLoading || !hasEntitlement("case_addons")) {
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
        Create case type
      </Button>
      <CaseTypeDialog open={dialogOpen} onOpenChange={setDialogOpen} />
    </>
  )
}
