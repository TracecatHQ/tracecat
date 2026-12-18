"use client"

import { WorkspaceCaseSettings } from "@/components/settings/workspace-case-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"

/** Workspace case settings. */
export default function WorkspaceCasesSettingsPage() {
  return (
    <WorkspaceSettingsPage title="Cases">
      {(workspace) => <WorkspaceCaseSettings workspace={workspace} />}
    </WorkspaceSettingsPage>
  )
}
