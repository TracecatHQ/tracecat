"use client"

import { PlatformAuditSettings } from "@/components/admin/platform-audit-settings"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AdminAuditSettingsPage() {
  return (
    <SettingsPage
      title="Audit logging"
      description="Send platform audit logs to your logs collector endpoint."
    >
      <PlatformAuditSettings />
    </SettingsPage>
  )
}
