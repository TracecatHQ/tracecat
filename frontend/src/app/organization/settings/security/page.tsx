"use client"

import { OrgSettingsSecurityForm } from "@/components/organization/org-settings-security"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function SecuritySettingsPage() {
  return (
    <SettingsPage title="IP allowlist">
      <OrgSettingsSecurityForm />
    </SettingsPage>
  )
}
