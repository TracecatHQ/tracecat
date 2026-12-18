"use client"

import { SettingsSection } from "@/components/settings/settings-layout"
import { WorkspaceDefaultViewsSettings } from "@/components/settings/workspace-default-views-settings"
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
          <SettingsSection title="Default views">
            <WorkspaceDefaultViewsSettings workspace={workspace} />
          </SettingsSection>
          <SettingsSection title="Destructive">
            <WorkspaceDeleteSettings workspace={workspace} />
          </SettingsSection>
        </>
      )}
    </WorkspaceSettingsPage>
  )
}
