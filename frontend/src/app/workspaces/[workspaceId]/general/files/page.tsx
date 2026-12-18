"use client"

import { WorkspaceFilesSettings } from "@/components/settings/workspace-files-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"

/** Workspace file settings. */
export default function WorkspaceFilesSettingsPage() {
  return (
    <WorkspaceSettingsPage title="Files">
      {(workspace) => <WorkspaceFilesSettings workspace={workspace} />}
    </WorkspaceSettingsPage>
  )
}
