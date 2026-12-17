"use client"

import { WorkspaceRuntimeSettings } from "@/components/settings/workspace-runtime-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"

/** Workspace workflow settings. */
export default function WorkspaceWorkflowsSettingsPage() {
  return (
    <WorkspaceSettingsPage title="Workflows">
      {(workspace) => <WorkspaceRuntimeSettings workspace={workspace} />}
    </WorkspaceSettingsPage>
  )
}
