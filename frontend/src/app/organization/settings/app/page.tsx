"use client"

import { OrgSettingsAppForm } from "@/components/organization/org-settings-app"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AppSettingsPage() {
  return (
    <SettingsPage title="Application settings">
      <OrgSettingsAppForm />
    </SettingsPage>
  )
}
