"use client"

import { useScopeCheck } from "@/components/auth/scope-guard"
import { CaseTransferSettings } from "@/components/settings/case-transfer-settings"
import { WorkspaceCaseSettings } from "@/components/settings/workspace-case-settings"
import { WorkspaceSettingsPage } from "@/components/settings/workspace-settings-page"
import { useEntitlements } from "@/hooks/use-entitlements"

/** Workspace case settings, with case export and import for those allowed. */
export default function WorkspaceCasesSettingsPage() {
  const canExport = useScopeCheck("case:export") === true
  const canImport = useScopeCheck("case:import") === true
  const { hasEntitlement } = useEntitlements()
  const showTransfer =
    (canExport || canImport) && hasEntitlement("case_import_export")

  return (
    <WorkspaceSettingsPage title="Cases">
      {(workspace) => (
        <>
          <WorkspaceCaseSettings workspace={workspace} />
          {showTransfer ? (
            <CaseTransferSettings
              workspaceId={workspace.id}
              canExport={canExport}
              canImport={canImport}
            />
          ) : null}
        </>
      )}
    </WorkspaceSettingsPage>
  )
}
