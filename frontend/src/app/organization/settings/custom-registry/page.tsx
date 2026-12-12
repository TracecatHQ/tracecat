"use client"

import { ArrowUpRight } from "lucide-react"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgSettingsCustomRegistryForm } from "@/components/organization/org-settings-custom-registry"
import { SettingsPage } from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function CustomRegistrySettingsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const customRegistryEnabled = hasEntitlement("custom_registry")

  if (isLoading) return <CenteredSpinner />

  return (
    <SettingsPage
      title="Repository"
      description="Connect the Git repository that hosts your organization's custom actions."
      width="wide"
    >
      {customRegistryEnabled ? (
        <OrgSettingsCustomRegistryForm />
      ) : (
        <div className="flex flex-1 items-center justify-center pb-8">
          <EntitlementRequiredEmptyState
            title="Upgrade required"
            description="Custom registry Git settings are unavailable on your current plan."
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
    </SettingsPage>
  )
}
