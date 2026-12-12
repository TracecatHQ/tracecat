"use client"

import { OrgSettingsSecurityForm } from "@/components/organization/org-settings-security"
import { MfaPolicyCard } from "@/components/settings/mfa-policy-card"
import {
  SettingsPage,
  SettingsSection,
} from "@/components/settings/settings-layout"

export default function SecuritySettingsPage() {
  return (
    <SettingsPage
      title="Security"
      description="Sign-in and network restrictions for this organization."
    >
      <SettingsSection
        title="Multi-factor authentication"
        description="Require members to verify with a hardware security key or passkey at every sign-in."
      >
        <MfaPolicyCard
          scope="organization"
          description="Applies to password, Google/OIDC, and SAML sign-in. Members without a key must register one at their next sign-in. You need a key registered in Settings > Security first."
        />
      </SettingsSection>
      <SettingsSection
        title="IP allowlist"
        description="Restrict access to this organization to trusted IP addresses, such as your VPN egress ranges."
      >
        <OrgSettingsSecurityForm />
      </SettingsSection>
    </SettingsPage>
  )
}
