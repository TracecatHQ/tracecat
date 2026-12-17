"use client"

import { notFound } from "next/navigation"
import type { ReactNode } from "react"
import type { WorkspaceRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

/** A settings page shell that loads and authorizes the current workspace. */
export function WorkspaceSettingsPage({
  title,
  children,
}: {
  title: string
  children: (workspace: WorkspaceRead) => ReactNode
}) {
  const canUpdateWorkspace = useScopeCheck("workspace:update")
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()

  if (canUpdateWorkspace === false) {
    notFound()
  }
  if (canUpdateWorkspace === undefined || workspaceLoading) {
    return <CenteredSpinner />
  }

  return (
    <SettingsPage title={title}>
      {workspaceError || !workspace ? (
        <AlertNotification
          level="error"
          message={
            workspaceError
              ? "Error loading workspace info."
              : "Workspace not found."
          }
        />
      ) : (
        children(workspace)
      )}
    </SettingsPage>
  )
}
