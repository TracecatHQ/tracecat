"use client"

import { ArrowUpRight } from "lucide-react"
import { ScopeGuard } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgSettingsSecretStores } from "@/components/organization/org-settings-secret-stores"
import { TablePage } from "@/components/page-toolbar"
import { Button } from "@/components/ui/button"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function SecretStoresSettingsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()

  if (isLoading) {
    return <CenteredSpinner />
  }

  return (
    <ScopeGuard
      scope="org:secret:read"
      fallback={
        <p className="p-6 text-sm text-muted-foreground">
          You do not have permission to view secret stores.
        </p>
      }
    >
      <TablePage>
        {hasEntitlement("external_secret_stores") ? (
          <OrgSettingsSecretStores />
        ) : (
          <div className="flex flex-1 items-center justify-center p-8">
            <EntitlementRequiredEmptyState
              title="Upgrade required"
              description="External secret stores are unavailable on your current plan."
            >
              <Button
                variant="link"
                asChild
                className="text-muted-foreground"
                size="sm"
              >
                <a
                  href="https://tracecat.com"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Learn more <ArrowUpRight className="size-4" />
                </a>
              </Button>
            </EntitlementRequiredEmptyState>
          </div>
        )}
      </TablePage>
    </ScopeGuard>
  )
}
