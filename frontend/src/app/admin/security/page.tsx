"use client"

import { PlatformSecuritySettings } from "@/components/admin/platform-security-settings"
import { MfaPolicyCard } from "@/components/settings/mfa-policy-card"
import { SecuritySettings } from "@/components/settings/security-settings"
import {
  SettingsCard,
  SettingsPage,
  SettingsSection,
} from "@/components/settings/settings-layout"

export default function AdminSecuritySettingsPage() {
  return (
    <SettingsPage title="Security">
      <SettingsSection title="Multi-factor authentication">
        <SettingsCard>
          <MfaPolicyCard
            scope="platform"
            description="Require platform admins to verify with a security key or passkey at every sign-in."
          />
        </SettingsCard>
      </SettingsSection>
      <SecuritySettings platform />
      <PlatformSecuritySettings />
    </SettingsPage>
  )
}
