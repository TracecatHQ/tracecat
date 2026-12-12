"use client"

import { OrgSettingsAppForm } from "@/components/organization/org-settings-app"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AppSettingsPage() {
  return (
    <SettingsPage
      title="Application settings"
      description="View and manage your organization application settings here."
    >
      <OrgSettingsAppForm />
    </SettingsPage>
  )
}
