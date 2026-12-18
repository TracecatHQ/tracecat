"use client"

import { OrgAgentOtelSettings } from "@/components/organization/org-agent-otel-settings"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AgentTelemetrySettingsPage() {
  return (
    <SettingsPage title="Telemetry">
      <OrgAgentOtelSettings />
    </SettingsPage>
  )
}
