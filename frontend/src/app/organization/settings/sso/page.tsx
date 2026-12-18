"use client"

import { OrgSettingsSsoForm } from "@/components/organization/org-settings-sso"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function SsoSettingsPage() {
  return (
    <SettingsPage title="SAML SSO">
      <OrgSettingsSsoForm />
    </SettingsPage>
  )
}
