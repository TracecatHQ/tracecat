"use client"

import { OrgSettingsSsoForm } from "@/components/organization/org-settings-sso"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function SsoSettingsPage() {
  return (
    <SettingsPage
      title="SAML SSO"
      description="View and manage your organization SAML SSO settings here."
    >
      <OrgSettingsSsoForm />
    </SettingsPage>
  )
}
