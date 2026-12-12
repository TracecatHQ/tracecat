"use client"

import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { SettingsPage } from "@/components/settings/settings-layout"
import { WorkspaceMembersTable } from "@/components/workspaces/workspace-members-table"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

export default function WorkspaceMembersPage() {
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  if (workspaceLoading) {
    return <CenteredSpinner />
  }
  let content = (
    <AlertNotification level="error" message="Workspace not found." />
  )
  if (workspaceError) {
    content = (
      <AlertNotification
        level="error"
        message="Error loading workspace info."
      />
    )
  } else if (workspace) {
    content = <WorkspaceMembersTable workspace={workspace} />
  }
  return (
    <SettingsPage
      title="Members"
      description="People who can access this workspace and their roles."
      width="wide"
    >
      {content}
    </SettingsPage>
  )
}
