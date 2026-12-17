"use client"

import { Loader2 } from "lucide-react"
import { workspacesGetWorkspace } from "@/client"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import type { SettingsSection } from "@/components/settings/settings-modal-context"
import { WorkspaceModelSettings } from "@/components/settings/workspace-model-settings"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useQuery } from "@/lib/query"

interface WorkspaceSettingsContainerProps {
  workspaceId: string
  activeSection: SettingsSection
}

export function WorkspaceSettingsContainer({
  workspaceId,
  activeSection,
}: WorkspaceSettingsContainerProps) {
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const {
    data: workspace,
    isLoading,
    error,
  } = useQuery({
    queryKey: ["workspace", workspaceId],
    queryFn: async () => workspacesGetWorkspace({ workspaceId }),
  })

  if (isLoading || entitlementsLoading) {
    return (
      <div className="flex items-center justify-center py-12">
        <Loader2 className="size-6 animate-spin text-muted-foreground" />
      </div>
    )
  }

  if (error || !workspace) {
    return (
      <div className="py-12 text-center text-sm text-muted-foreground">
        Failed to load workspace settings.
      </div>
    )
  }

  switch (activeSection) {
    case "workspace-models":
      return hasEntitlement("agent_addons") ? (
        <WorkspaceModelSettings workspace={workspace} />
      ) : (
        <UpgradeRequired description="Workspace AI model subset controls are unavailable on your current plan." />
      )
    default:
      return null
  }
}

function UpgradeRequired({ description }: { description: string }) {
  return (
    <div className="flex flex-1 items-center justify-center py-12">
      <EntitlementRequiredEmptyState description={description} />
    </div>
  )
}
