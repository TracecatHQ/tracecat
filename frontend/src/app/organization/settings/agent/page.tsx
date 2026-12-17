"use client"

import { OrgSettingsAgentForm } from "@/components/organization/org-settings-agent"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AgentSettingsPage() {
  return (
    <SettingsPage title="Configuration">
      <OrgSettingsAgentForm />
    </SettingsPage>
  )
}
