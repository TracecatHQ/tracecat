"use client"

import { OrgSettingsAuditForm } from "@/components/organization/org-settings-audit"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AuditSettingsPage() {
  return (
    <SettingsPage
      title="Audit logging"
      description="Send audit logs to your logs collector endpoint."
    >
      <OrgSettingsAuditForm />
    </SettingsPage>
  )
}
