"use client"

import { notFound } from "next/navigation"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { CaseTransferSettings } from "@/components/settings/case-transfer-settings"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Workspace settings page for exporting and importing cases. */
export default function WorkspaceCaseExportImportPage() {
  const workspaceId = useWorkspaceId()
  const canExport = useScopeCheck("case:export")
  const canImport = useScopeCheck("case:import")
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements()

  if (canExport === false && canImport === false) {
    notFound()
  }
  if (
    canExport === undefined ||
    canImport === undefined ||
    entitlementsLoading ||
    !hasEntitlementData
  ) {
    return <CenteredSpinner />
  }
  if (!hasEntitlement("case_import_export")) {
    return (
      <div className="flex h-full flex-col">
        <div className="flex flex-1 items-center justify-center">
          <EntitlementRequiredEmptyState description="Case export and import are unavailable on your current plan." />
        </div>
      </div>
    )
  }
  return (
    <SettingsPage title="Export and import">
      <CaseTransferSettings
        workspaceId={workspaceId}
        canExport={canExport}
        canImport={canImport}
      />
    </SettingsPage>
  )
}
