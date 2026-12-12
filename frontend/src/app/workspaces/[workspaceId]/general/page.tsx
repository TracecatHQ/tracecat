"use client"

import { notFound } from "next/navigation"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  SettingsPage,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { WorkspaceCaseSettings } from "@/components/settings/workspace-case-settings"
import { WorkspaceDeleteSettings } from "@/components/settings/workspace-delete-settings"
import { WorkspaceFilesSettings } from "@/components/settings/workspace-files-settings"
import { WorkspaceGeneralSettings } from "@/components/settings/workspace-general-settings"
import { WorkspaceRuntimeSettings } from "@/components/settings/workspace-runtime-settings"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

/** Workspace general settings: rename, workflows, cases, files and deletion. */
export default function WorkspaceGeneralSettingsPage() {
  const canUpdateWorkspace = useScopeCheck("workspace:update")
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()

  if (canUpdateWorkspace === false) {
    notFound()
  }
  if (canUpdateWorkspace === undefined || workspaceLoading) {
    return <CenteredSpinner />
  }

  return (
    <SettingsPage
      title="General"
      description="Manage this workspace's name and defaults."
    >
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
        <>
          <SettingsSection title="Rename">
            <WorkspaceGeneralSettings workspace={workspace} />
          </SettingsSection>
          <SettingsSection title="Workflows">
            <WorkspaceRuntimeSettings workspace={workspace} />
          </SettingsSection>
          <SettingsSection title="Cases">
            <WorkspaceCaseSettings workspace={workspace} />
          </SettingsSection>
          <SettingsSection title="Files">
            <WorkspaceFilesSettings workspace={workspace} />
          </SettingsSection>
          <SettingsSection title="Destructive">
            <WorkspaceDeleteSettings workspace={workspace} />
          </SettingsSection>
        </>
      )}
    </SettingsPage>
  )
}
