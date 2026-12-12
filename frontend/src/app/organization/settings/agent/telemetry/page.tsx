"use client"

import { OrgAgentOtelSettings } from "@/components/organization/org-agent-otel-settings"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AgentTelemetrySettingsPage() {
  return (
    <SettingsPage
      title="Telemetry"
      description="Export agent runtime telemetry to an OTel-compatible collector."
    >
      <OrgAgentOtelSettings />
    </SettingsPage>
  )
}
