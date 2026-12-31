"use client"

import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { toast } from "@/components/ui/use-toast"
import { useContentPack, useInstallContentPack } from "@/hooks/use-content-pack"
import { getApiErrorDetail } from "@/lib/errors"

function isNewerVersion(candidate: string, current: string): boolean {
  return candidate.localeCompare(current, undefined, { numeric: true }) > 0
}

function hasInstalledResources(
  ids:
    | {
        agent_ids?: Record<string, string>
        skill_ids?: Record<string, string>
        workflow_ids?: Record<string, string>
        response_action_ids?: Record<string, string>
        table_ids?: Record<string, string>
      }
    | undefined
): boolean {
  return [
    ids?.agent_ids,
    ids?.skill_ids,
    ids?.workflow_ids,
    ids?.response_action_ids,
    ids?.table_ids,
  ].some((resourceIds) => Object.keys(resourceIds ?? {}).length > 0)
}

/** Workspace-level installation controls for the built-in content pack. */
export function WorkspaceContentPackSettings({
  workspaceId,
}: {
  workspaceId: string
}) {
  const canReadAgents = useScopeCheck("agent:read")
  const canCreateAgents = useScopeCheck("agent:create")
  const canUpdateAgents = useScopeCheck("agent:update")
  const canCreateTables = useScopeCheck("table:create")
  const canUpdateTables = useScopeCheck("table:update")
  const canCreateWorkflows = useScopeCheck("workflow:create")
  const canUpdateWorkflows = useScopeCheck("workflow:update")
  const canCreateSchedules = useScopeCheck("schedule:create")
  const canUpdateSchedules = useScopeCheck("schedule:update")
  const canInstall =
    canReadAgents === true &&
    canCreateAgents === true &&
    canUpdateAgents === true &&
    canCreateTables === true &&
    canUpdateTables === true &&
    canCreateWorkflows === true &&
    canUpdateWorkflows === true &&
    canCreateSchedules === true &&
    canUpdateSchedules === true
  const { contentPack, contentPackLoading, contentPackError } = useContentPack(
    workspaceId,
    { enabled: canInstall }
  )
  const { installContentPack, installPending } =
    useInstallContentPack(workspaceId)

  if (!canInstall) {
    return null
  }

  const install = contentPack?.install
  const hasManagedTarget = install?.has_managed_target === true
  const installedVersion = install?.installed_version
  const availableVersion = install?.available_version ?? contentPack?.version
  const upgradeAvailable =
    installedVersion != null &&
    availableVersion != null &&
    isNewerVersion(availableVersion, installedVersion)
  const partiallyInstalled =
    install !== undefined &&
    !install.installed &&
    (installedVersion != null || hasInstalledResources(install))

  let description = "Not installed"
  if (contentPackLoading && !contentPack) {
    description = "Checking built-in content status."
  } else if (contentPackError && !contentPack) {
    description = "Built-in content status is unavailable."
  } else if (hasManagedTarget) {
    description = "Managed by Tracecat rollouts"
  } else if (upgradeAvailable && availableVersion) {
    description = `Version ${availableVersion} available`
  } else if (install?.installed) {
    description = installedVersion
      ? `Installed version ${installedVersion}`
      : `Installed version ${contentPack?.version ?? "unknown"}`
  } else if (partiallyInstalled) {
    description = installedVersion
      ? `Some resources are missing from version ${installedVersion}`
      : "Some built-in resources are missing"
  }

  let actionLabel: string | null = null
  if (upgradeAvailable) {
    actionLabel = "Upgrade"
  } else if (partiallyInstalled) {
    actionLabel = "Reinstall missing"
  } else if (install && !install.installed) {
    actionLabel = "Install"
  }

  const handleInstall = async () => {
    try {
      await installContentPack()
      toast({
        title: "Built-in content pack installed",
        variant: "success",
      })
    } catch (error) {
      toast({
        title: "Could not install the built-in content pack",
        description:
          getApiErrorDetail(error) ??
          (error instanceof Error ? error.message : "Please try again."),
        variant: "destructive",
      })
    }
  }

  return (
    <SettingsSection title="Built-in content">
      <SettingsCard>
        <SettingsRow label="Built-in content pack" description={description}>
          {actionLabel && !hasManagedTarget ? (
            <Button
              size="sm"
              variant="outline"
              disabled={installPending || !install}
              onClick={() => void handleInstall()}
            >
              {installPending ? "Installing..." : actionLabel}
            </Button>
          ) : null}
        </SettingsRow>
      </SettingsCard>
    </SettingsSection>
  )
}
