"use client"

import { OrgSettingsAgentForm } from "@/components/organization/org-settings-agent"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AgentSettingsPage() {
  return (
    <SettingsPage
      title="Configuration"
      description="Configure AI models and credentials for your organization's agent operations."
    >
      <OrgSettingsAgentForm />
    </SettingsPage>
  )
}
