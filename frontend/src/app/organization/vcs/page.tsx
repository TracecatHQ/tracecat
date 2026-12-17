"use client"

import { useScopeCheck } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgVCSSettings } from "@/components/organization/org-vcs-settings"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function VCSSettingsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const canViewVcs = useScopeCheck("org:vcs:read")

  // Show loading while feature flags or scopes are being fetched
  if (isLoading || canViewVcs === undefined) {
    return <CenteredSpinner />
  }

  return (
    <SettingsPage
      title="Git sync"
      description="Sync workflows to and from your private Git repository."
    >
      {!canViewVcs ? (
        <div className="flex flex-1 items-center justify-center pb-8 text-sm text-muted-foreground">
          You don&apos;t have permission to view Git provider credentials.
        </div>
      ) : hasEntitlement("git_sync") ? (
        <OrgVCSSettings />
      ) : (
        <div className="flex flex-1 items-center justify-center pb-8">
          <EntitlementRequiredEmptyState description="Git sync is unavailable on your current plan." />
        </div>
      )}
    </SettingsPage>
  )
}
