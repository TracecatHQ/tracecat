"use client"

import { DatabaseIcon } from "lucide-react"
import { useEffect, useState } from "react"
import {
  type CaseFieldReadMinimal,
  casesDeleteField,
  casesUpdateFieldsOrder,
} from "@/client"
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
  const [optimisticFields, setOptimisticFields] = useState<
    CaseFieldReadMinimal[] | null
  >(null)

  useEffect(() => {
    setOptimisticFields(null)
  }, [caseFields])

  const {
    mutateAsync: reorderCaseFields,
    isPending: reorderCaseFieldsIsPending,
  } = useMutation({
    mutationFn: async (fieldIds: string[]) => {
      return await casesUpdateFieldsOrder({
        workspaceId,
        requestBody: { field_ids: fieldIds },
      })
    },
    onSuccess: async () => {
      await invalidateCaseFieldQueries(queryClient, workspaceId)
    },
    onError: (error) => {
      setOptimisticFields(null)
      console.error("Failed to reorder case fields", error)
      toast({
        title: "Error reordering fields",
        description:
          getApiErrorDetail(error) ??
          "Failed to update field order. Please try again.",
        variant: "destructive",
      })
    },
  })

  const handleReorderFields = async (orderedIds: string[]) => {
    if (!caseFields) {
      return
    }
    const reserved = caseFields.filter((f) => f.reserved)
    const customById = new Map(
      caseFields.filter((f) => !f.reserved).map((f) => [f.id, f])
    )
    const reorderedCustom: CaseFieldReadMinimal[] = []
    const seen = new Set<string>()
    for (const id of orderedIds) {
      const found = customById.get(id)
      if (found && !seen.has(id)) {
        seen.add(id)
        reorderedCustom.push({ ...found, position: reorderedCustom.length })
      }
    }
    for (const field of caseFields) {
      if (!field.reserved && !seen.has(field.id)) {
        reorderedCustom.push({ ...field, position: reorderedCustom.length })
      }
    }
    setOptimisticFields([...reserved, ...reorderedCustom])
    await reorderCaseFields(orderedIds)
  }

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
        description="Custom fields add your own columns to every case."
      />
    )
  }

  return (
    <TablePage>
      <CustomFieldsTable
        fields={optimisticFields ?? caseFields}
        onDeleteField={handleDeleteField}
        onReorderFields={handleReorderFields}
        isDeleting={deleteCaseFieldIsPending}
        isReordering={reorderCaseFieldsIsPending}
      />
    </TablePage>
  )
}
