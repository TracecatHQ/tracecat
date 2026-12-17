"use client"

import { ScopeGuard } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgSettingsBrandingForm } from "@/components/organization/org-settings-branding"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function BrandingSettingsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()

  if (isLoading) {
    return <CenteredSpinner />
  }

  return (
    <ScopeGuard
      scope="org:settings:read"
      fallback={<p>You do not have permission to view branding settings.</p>}
    >
      <SettingsPage
        title="Branding"
        description="Set your organization's logo, primary colors, and sign-in page notice."
      >
        {hasEntitlement("custom_branding") ? (
          <OrgSettingsBrandingForm />
        ) : (
          <div className="flex flex-1 items-center justify-center pb-8">
            <EntitlementRequiredEmptyState description="Custom branding is unavailable on your current plan." />
          </div>
        )}
      </SettingsPage>
    </ScopeGuard>
  )
}
