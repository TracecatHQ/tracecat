"use client"

import { DatabaseIcon } from "lucide-react"
import { casesDeleteField } from "@/client"
import { CaseSettingsEmptyState } from "@/components/cases/case-settings-page"
import { CustomFieldsTable } from "@/components/cases/custom-fields-table"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TablePage } from "@/components/page-toolbar"
import { toast } from "@/components/ui/use-toast"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { invalidateCaseFieldQueries } from "@/lib/cases/invalidation"
import { getApiErrorDetail } from "@/lib/errors"
import { useCaseFields } from "@/lib/hooks"
import { useMutation, useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Case custom fields (case columns) configuration page. */
export function CustomFieldsView() {
  const workspaceId = useWorkspaceId()
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  const queryClient = useQueryClient()

  const { caseFields, caseFieldsIsLoading, caseFieldsError } =
    useCaseFields(workspaceId)

  const { mutateAsync: deleteCaseField, isPending: deleteCaseFieldIsPending } =
    useMutation({
      mutationFn: async (fieldId: string) => {
        return await casesDeleteField({
          workspaceId,
          fieldId,
        })
      },
      onSuccess: async () => {
        await invalidateCaseFieldQueries(queryClient, workspaceId)
        toast({
          title: "Field deleted",
          description: "The case field was deleted successfully.",
        })
      },
      onError: (error) => {
        console.error("Failed to delete case field", error)
        toast({
          title: "Error deleting field",
          description:
            getApiErrorDetail(error) ??
            "Failed to delete the case field. Please try again.",
          variant: "destructive",
        })
      },
    })

  const handleDeleteField = async (fieldId: string) => {
    // Ensure caseFields exists before attempting to find a field
    if (!caseFields) {
      return
    }

    // Find the field to check if it's reserved
    const field = caseFields.find((f) => f.id === fieldId)

    // Don't allow deletion of reserved fields
    if (field && field.reserved) {
      return
    }

    await deleteCaseField(fieldId)
  }

  if (workspaceLoading || caseFieldsIsLoading) {
    return <CenteredSpinner />
  }

  if (workspaceError) {
    return (
      <AlertNotification
        level="error"
        message="Error loading workspace info."
      />
    )
  }

  if (!workspace) {
    return <AlertNotification level="error" message="Workspace not found." />
  }

  if (caseFieldsError || !caseFields) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading case fields: ${caseFieldsError?.message || "Unknown error"}`}
      />
    )
  }

  if (caseFields.filter((field) => !field.reserved).length === 0) {
    return (
      <CaseSettingsEmptyState
        icon={<DatabaseIcon className="size-6" />}
        title="No custom fields defined yet"
        description="Custom fields add your own columns to every case. Create your first one from the top bar."
      />
    )
  }

  return (
    <TablePage>
      <CustomFieldsTable
        fields={caseFields}
        onDeleteField={handleDeleteField}
        isDeleting={deleteCaseFieldIsPending}
      />
    </TablePage>
  )
}
