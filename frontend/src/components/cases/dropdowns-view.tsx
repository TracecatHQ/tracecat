"use client"

import { ListIcon } from "lucide-react"
import {
  CaseSettingsEmptyState,
  CaseSettingsEntitlementState,
} from "@/components/cases/case-settings-page"
import { DropdownsTable } from "@/components/cases/dropdowns-table"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TablePage } from "@/components/page-toolbar"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { useCaseDropdownDefinitions } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Case dropdowns configuration page. */
export function DropdownsView() {
  const workspaceId = useWorkspaceId()
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")

  const {
    dropdownDefinitions,
    dropdownDefinitionsIsLoading,
    dropdownDefinitionsError,
    deleteDropdownDefinition,
    deleteDropdownDefinitionIsPending,
    updateDropdownDefinition,
    updateDropdownDefinitionIsPending,
    addDropdownOption,
    updateDropdownOption,
    deleteDropdownOption,
    reorderDropdownOptions,
  } = useCaseDropdownDefinitions(workspaceId, caseAddonsEnabled)

  // Check feature flag loading first
  if (entitlementsLoading) {
    return <CenteredSpinner />
  }

  // Show enterprise-only message if feature is not enabled
  if (!caseAddonsEnabled) {
    return (
      <CaseSettingsEntitlementState description="Case dropdowns are only available on enterprise plans." />
    )
  }

  if (workspaceLoading || dropdownDefinitionsIsLoading) {
    return <CenteredSpinner />
  }

  if (workspaceError) {
    return (
      <AlertNotification
        level="error"
        message="Error loading workspace info."
      />
    )
  }

  if (!workspace) {
    return <AlertNotification level="error" message="Workspace not found." />
  }

  if (dropdownDefinitionsError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading dropdowns: ${dropdownDefinitionsError.message}`}
      />
    )
  }

  if (!dropdownDefinitions || dropdownDefinitions.length === 0) {
    return (
      <CaseSettingsEmptyState
        icon={<ListIcon className="size-6" />}
        title="No dropdowns defined yet"
        description="Dropdowns add single-select properties to every case. Create your first one from the top bar."
      />
    )
  }

  return (
    <TablePage>
      <DropdownsTable
        definitions={dropdownDefinitions}
        onDeleteDefinition={async (id) => {
          await deleteDropdownDefinition({
            workspaceId,
            definitionId: id,
          })
        }}
        onUpdateDefinition={async (id, params) => {
          await updateDropdownDefinition({
            workspaceId,
            definitionId: id,
            requestBody: params,
          })
        }}
        onAddOption={async (definitionId, option) => {
          await addDropdownOption({
            workspaceId,
            definitionId,
            requestBody: option,
          })
        }}
        onUpdateOption={async (definitionId, optionId, option) => {
          await updateDropdownOption({
            workspaceId,
            definitionId,
            optionId,
            requestBody: option,
          })
        }}
        onDeleteOption={async (definitionId, optionId) => {
          await deleteDropdownOption({
            workspaceId,
            definitionId,
            optionId,
          })
        }}
        onReorderOptions={async (definitionId, optionIds) => {
          await reorderDropdownOptions({
            workspaceId,
            definitionId,
            requestBody: optionIds,
          })
        }}
        isDeleting={deleteDropdownDefinitionIsPending}
        isUpdating={updateDropdownDefinitionIsPending}
      />
    </TablePage>
  )
}
