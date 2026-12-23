"use client"

import { SettingsSection } from "@/components/settings/settings-layout"
import { WorkspaceDefaultViewsSettings } from "@/components/settings/workspace-default-views-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"

/** Workspace default view settings. */
export default function WorkspaceViewsSettingsPage() {
  return (
    <WorkspaceSettingsPage title="Views">
      {(workspace) => (
        <SettingsSection title="Default views">
          <WorkspaceDefaultViewsSettings workspace={workspace} />
        </SettingsSection>
      )}
    </WorkspaceSettingsPage>
  )
}
