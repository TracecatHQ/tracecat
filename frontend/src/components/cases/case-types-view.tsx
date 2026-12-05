"use client"

import { ShapesIcon } from "lucide-react"
import { useState } from "react"
import type { CaseTypeReadMinimal } from "@/client"
import { CaseTypeSheet } from "@/components/cases/case-type-sheet"
import { CaseTypesTable } from "@/components/cases/case-types-table"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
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
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { toast } from "@/components/ui/use-toast"
import { useCaseTypeMutations, useCaseTypes } from "@/hooks/use-case-types"
import { useEntitlements } from "@/hooks/use-entitlements"
import { getApiErrorDetail } from "@/lib/errors"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Case types tab under /cases: a column view with create, edit, and delete. */
export function CaseTypesView() {
  const workspaceId = useWorkspaceId()
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")
  const { caseTypes, caseTypesIsLoading, caseTypesError } = useCaseTypes(
    workspaceId,
    caseAddonsEnabled
  )
  const { deleteCaseType } = useCaseTypeMutations(workspaceId)
  const [editing, setEditing] = useState<CaseTypeReadMinimal | null>(null)
  const [deleting, setDeleting] = useState<CaseTypeReadMinimal | null>(null)
  const [duplicating, setDuplicating] = useState<CaseTypeReadMinimal | null>(
    null
  )

  if (entitlementsLoading) {
    return <CenteredSpinner />
  }
  if (!caseAddonsEnabled) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full max-w-[1000px] items-center justify-center py-8">
          <EntitlementRequiredEmptyState
            title="Enterprise only"
            description="Case types are only available on enterprise plans."
          />
        </div>
      </div>
    )
  }
  if (caseTypesIsLoading) {
    return <CenteredSpinner />
  }
  if (caseTypesError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading case types: ${caseTypesError.message}`}
      />
    )
  }

  async function handleDelete(caseType: CaseTypeReadMinimal) {
    try {
      await deleteCaseType.mutateAsync(caseType.ref)
      toast({ title: "Case type deleted" })
    } catch (error) {
      toast({
        title: "Error deleting case type",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    } finally {
      setDeleting(null)
    }
  }

  return (
    <div className="flex size-full min-h-0 flex-col">
      {!caseTypes || caseTypes.length === 0 ? (
        <Empty className="h-full">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <ShapesIcon className="size-6" />
            </EmptyMedia>
            <EmptyTitle>No case types defined yet</EmptyTitle>
            <EmptyDescription>
              Add your first case type using the button in the header
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : (
        <CaseTypesTable
          caseTypes={caseTypes}
          onEdit={setEditing}
          onDuplicate={setDuplicating}
          onDelete={setDeleting}
        />
      )}
      <CaseTypeSheet
        open={editing !== null}
        onOpenChange={(open) => {
          if (!open) {
            setEditing(null)
          }
        }}
        editRef={editing?.ref}
      />
      <CaseTypeSheet
        open={duplicating !== null}
        onOpenChange={(open) => {
          if (!open) {
            setDuplicating(null)
          }
        }}
        duplicateRef={duplicating?.ref}
      />
      <AlertDialog
        open={deleting !== null}
        onOpenChange={(open) => {
          if (!open) {
            setDeleting(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete case type</AlertDialogTitle>
            <AlertDialogDescription>
              Delete the case type {deleting?.name}? A case type that cases
              already use cannot be deleted.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={deleteCaseType.isPending}
              onClick={(event) => {
                event.preventDefault()
                if (deleting) {
                  void handleDelete(deleting)
                }
              }}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
