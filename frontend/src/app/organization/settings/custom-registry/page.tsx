"use client"

import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgSettingsCustomRegistryForm } from "@/components/organization/org-settings-custom-registry"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function CustomRegistrySettingsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const customRegistryEnabled = hasEntitlement("custom_registry")

  if (isLoading) return <CenteredSpinner />

  if (!customRegistryEnabled) {
    return (
      <EntitlementRequiredEmptyState description="Custom registry is unavailable on your current plan." />
    )
  }
  return (
    <SettingsPage title="Repository">
      <OrgSettingsCustomRegistryForm />
    </SettingsPage>
  )
}
