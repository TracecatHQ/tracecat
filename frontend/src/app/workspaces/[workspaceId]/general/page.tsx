"use client"

import { SettingsSection } from "@/components/settings/settings-layout"
import { WorkspaceContentPackSettings } from "@/components/settings/workspace-content-pack-settings"
import { WorkspaceDeleteSettings } from "@/components/settings/workspace-delete-settings"
import { WorkspaceGeneralSettings } from "@/components/settings/workspace-general-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"

/** Workspace details and destructive settings. */
export default function WorkspaceDetailsSettingsPage() {
  return (
    <WorkspaceSettingsPage title="Details">
      {(workspace) => (
        <>
          <SettingsSection title="Rename">
            <WorkspaceGeneralSettings workspace={workspace} />
          </SettingsSection>
          <WorkspaceContentPackSettings workspaceId={workspace.id} />
          <SettingsSection title="Destructive">
            <WorkspaceDeleteSettings workspace={workspace} />
          </SettingsSection>
        </>
      )}
    </WorkspaceSettingsPage>
  )
}
