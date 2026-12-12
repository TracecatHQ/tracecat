"use client"

import type { ReactNode } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  OrgSettingsScim,
  SCIM_DESCRIPTION,
} from "@/components/organization/org-settings-scim"
import { SettingsPage } from "@/components/settings/settings-layout"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { useEntitlements } from "@/hooks/use-entitlements"

function PageShell({ children }: { children: ReactNode }) {
  return (
    <SettingsPage
      title="SCIM provisioning"
      description={SCIM_DESCRIPTION}
      width="wide"
    >
      {children}
    </SettingsPage>
  )
}

export default function ScimSettingsPage() {
  const { hasEntitlement, hasEntitlementData, isLoading } = useEntitlements()
  const canManage = useScopeCheck("org:scim:manage")

  if (isLoading || canManage === undefined) {
    return (
      <PageShell>
        <CenteredSpinner />
      </PageShell>
    )
  }
  if (!hasEntitlementData) {
    return (
      <PageShell>
        <Alert>
          <AlertTitle>Unable to check plan access</AlertTitle>
          <AlertDescription>Reload the page to try again.</AlertDescription>
          <Button variant="outline" onClick={() => window.location.reload()}>
            Reload
          </Button>
        </Alert>
      </PageShell>
    )
  }
  if (!hasEntitlement("rbac_addons")) {
    return (
      <PageShell>
        <EntitlementRequiredEmptyState
          title="Not available on your plan"
          description="SCIM provisioning requires the access control add-on. Contact your Tracecat account team to enable it."
        />
      </PageShell>
    )
  }
  if (!canManage) {
    return (
      <PageShell>
        <EntitlementRequiredEmptyState
          title="You lack permission"
          description="You need permission to manage SCIM provisioning."
        />
      </PageShell>
    )
  }
  return (
    <PageShell>
      <OrgSettingsScim />
    </PageShell>
  )
}
