"use client"

import { useRouter } from "next/navigation"
import { useState } from "react"
import type { WorkspaceRead } from "@/client"
import { OrgWorkspaceDeleteDialog } from "@/components/organization/org-workspace-delete-dialog"
import { Button } from "@/components/ui/button"
import { useWorkspaceSettings } from "@/lib/hooks"

/** Deletes the workspace after a typed confirmation. */
export function WorkspaceDeleteSettings({
  workspace,
}: {
  workspace: WorkspaceRead
}) {
  const router = useRouter()
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false)
  const { deleteWorkspace, isDeleting } = useWorkspaceSettings(
    workspace.id,
    () => router.push("/workspaces")
  )

  async function handleDeleteWorkspace() {
    await deleteWorkspace()
    setDeleteDialogOpen(false)
  }

  return (
    <>
      <div className="flex items-center justify-between gap-4 rounded-md border border-destructive p-4">
        <div className="space-y-1">
          <p className="text-sm font-medium">Delete this workspace</p>
          <p className="text-sm text-muted-foreground">
            Once deleted, this workspace and all its data cannot be recovered.
          </p>
        </div>
        <Button
          variant="destructive"
          size="sm"
          onClick={() => setDeleteDialogOpen(true)}
          disabled={isDeleting}
        >
          Delete workspace
        </Button>
      </div>
      <OrgWorkspaceDeleteDialog
        open={deleteDialogOpen}
        onOpenChange={setDeleteDialogOpen}
        workspaceName={workspace.name}
        onConfirm={handleDeleteWorkspace}
        isDeleting={isDeleting}
      />
    </>
  )
}
