"use client"

import { PlatformSlackAppSettings } from "@/components/admin/platform-slack-app-settings"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AdminSlackAppPage() {
  return (
    <SettingsPage title="Slack app">
      <PlatformSlackAppSettings />
    </SettingsPage>
  )
}
