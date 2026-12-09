"use client"

import {
  type CaseDurationFormValues,
  formValuesToAnchor,
} from "@/components/cases/case-duration-anchors"
import { CaseDurationDialog } from "@/components/cases/case-duration-dialog"
import { toast } from "@/components/ui/use-toast"
import { createCaseDurationDefinition } from "@/lib/case-durations"
import { useMutation, useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

interface AddCaseDurationDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function AddCaseDurationDialog({
  open,
  onOpenChange,
}: AddCaseDurationDialogProps) {
  const workspaceId = useWorkspaceId()
  const queryClient = useQueryClient()

  const { mutateAsync: handleCreate, isPending } = useMutation({
    mutationFn: async (values: CaseDurationFormValues) => {
      if (!workspaceId) {
        throw new Error("Workspace ID is required")
      }

      const payload = {
        name: values.name.trim(),
        description: values.description?.trim() || null,
        start_anchor: formValuesToAnchor(values.start),
        end_anchor: formValuesToAnchor(values.end),
      }

      await createCaseDurationDefinition(workspaceId, payload)
    },
    onSuccess: async () => {
      if (!workspaceId) {
        return
      }

      await queryClient.invalidateQueries({
        queryKey: ["case-duration-definitions", workspaceId],
      })

      toast({
        title: "Duration created",
        description: "The case duration definition was added successfully.",
      })

      onOpenChange(false)
    },
    onError: (error: unknown) => {
      console.error("Failed to create case duration definition", error)
      toast({
        title: "Error creating duration",
        description:
          error instanceof Error
            ? error.message
            : "Failed to create the case duration definition. Please try again.",
        variant: "destructive",
      })
    },
  })

  const onSubmit = (values: CaseDurationFormValues) => {
    void handleCreate(values)
  }

  return (
    <CaseDurationDialog
      open={open}
      onOpenChange={onOpenChange}
      title="Create duration"
      description="Measure the time between two field changes or case events."
      submitLabel={isPending ? "Creating..." : "Create duration"}
      isSubmitting={isPending}
      onSubmit={onSubmit}
    />
  )
}
