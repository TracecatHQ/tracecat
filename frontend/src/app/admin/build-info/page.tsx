"use client"

import { PlatformBuildInfo } from "@/components/admin/platform-build-info"
import { SettingsPage } from "@/components/settings/settings-layout"

export default function AdminBuildPage() {
  return (
    <SettingsPage
      title="Build"
      description="Version and build details of this deployment."
    >
      <PlatformBuildInfo />
    </SettingsPage>
  )
}
