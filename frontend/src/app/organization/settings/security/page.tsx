"use client"

import { OrgSettingsSecurityForm } from "@/components/organization/org-settings-security"
import {
  SettingsPage,
  SettingsSection,
} from "@/components/settings/settings-layout"

export default function SecuritySettingsPage() {
  return (
    <SettingsPage title="IP allowlist">
      <SettingsSection
        title="IP allowlist"
        description="Restrict access to this organization to trusted IP addresses, such as your VPN egress ranges."
      >
        <OrgSettingsSecurityForm />
      </SettingsSection>
    </SettingsPage>
  )
}
