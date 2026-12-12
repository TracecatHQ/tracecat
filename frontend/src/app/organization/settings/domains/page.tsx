"use client"

import { OrgSettingsDomains } from "@/components/organization/org-settings-domains"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function DomainsSettingsPage() {
  return (
    <SettingsPage
      title="Domains"
      description="View domains currently assigned to your organization."
      width="wide"
    >
      <OrgSettingsDomains />
    </SettingsPage>
  )
}
