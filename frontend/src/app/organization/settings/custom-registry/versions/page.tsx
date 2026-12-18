"use client"

import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  OrgRegistryVersions,
  OrgRegistryVersionsShell,
} from "@/components/organization/org-registry-versions"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function CustomRegistryVersionsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const customRegistryEnabled = hasEntitlement("custom_registry")

  if (isLoading) return <CenteredSpinner />

  if (!customRegistryEnabled) {
    return (
      <OrgRegistryVersionsShell>
        <div className="flex flex-1 items-center justify-center pb-8">
          <EntitlementRequiredEmptyState description="Custom registry versions are unavailable on your current plan." />
        </div>
      </OrgRegistryVersionsShell>
    )
  }

  return <OrgRegistryVersions />
}
