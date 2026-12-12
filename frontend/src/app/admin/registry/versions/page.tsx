"use client"

import { PlatformRegistryVersionsTable } from "@/components/admin/platform-registry-versions-table"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AdminRegistryVersionsPage() {
  return (
    <SettingsPage
      title="Versions"
      description="Registry versions across all repositories. Promote a version to make it the current active version."
      width="wide"
    >
      <PlatformRegistryVersionsTable />
    </SettingsPage>
  )
}
