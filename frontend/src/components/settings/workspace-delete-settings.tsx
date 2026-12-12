"use client"

import { useRouter } from "next/navigation"
import { useState } from "react"
import type { WorkspaceRead } from "@/client"
import { OrgWorkspaceDeleteDialog } from "@/components/organization/org-workspace-delete-dialog"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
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
      <SettingsCard variant="destructive">
        <SettingsRow
          label="Delete this workspace"
          description="Once deleted, this workspace and all its data cannot be recovered."
        >
          <Button
            variant="destructive"
            size="sm"
            onClick={() => setDeleteDialogOpen(true)}
            disabled={isDeleting}
          >
            Delete workspace
          </Button>
        </SettingsRow>
      </SettingsCard>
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
