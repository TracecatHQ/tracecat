"use client"

import { PlatformRegistrySettings } from "@/components/admin/platform-registry-settings"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AdminRegistrySettingsPage() {
  return (
    <SettingsPage
      title="Settings"
      description="Configure platform registry settings."
    >
      <PlatformRegistrySettings />
    </SettingsPage>
  )
}
