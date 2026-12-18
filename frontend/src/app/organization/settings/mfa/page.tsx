"use client"

import { MfaPolicyCard } from "@/components/settings/mfa-policy-card"
import {
  SettingsCard,
  SettingsPage,
  SettingsSection,
} from "@/components/settings/settings-layout"

export default function MfaSettingsPage() {
  return (
    <SettingsPage title="MFA">
      <SettingsSection title="Multi-factor authentication">
        <SettingsCard>
          <MfaPolicyCard
            scope="organization"
            description="Require a security key or passkey at every sign-in. Register your own key before enabling this policy."
          />
        </SettingsCard>
      </SettingsSection>
    </SettingsPage>
  )
}
