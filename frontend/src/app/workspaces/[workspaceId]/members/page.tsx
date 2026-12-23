"use client"

import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TablePage } from "@/components/page-toolbar"
import { WorkspaceMembersTable } from "@/components/workspaces/workspace-members-table"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

export default function WorkspaceMembersPage() {
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  if (workspaceLoading) {
    return <CenteredSpinner />
  }
  if (workspaceError || !workspace) {
    return (
      <TablePage className="p-4">
        <AlertNotification
          level="error"
          message={
            workspaceError
              ? "Error loading workspace info."
              : "Workspace not found."
          }
        />
      </TablePage>
    )
  }
  return (
    <TablePage>
      <WorkspaceMembersTable workspace={workspace} />
    </TablePage>
  )
}
