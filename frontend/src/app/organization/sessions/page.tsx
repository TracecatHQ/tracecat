"use client"

import { OrgSessionsTable } from "@/components/organization/org-sessions-table"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function SessionsPage() {
  return (
    <SettingsPage
      title="Organization sessions"
      description="Manage organization user sessions here."
      width="wide"
    >
      <div className="space-y-4">
        <>
          <h6 className="text-sm font-semibold">Manage sessions</h6>
          <OrgSessionsTable />
        </>
      </div>
    </SettingsPage>
  )
}
