"use client"

import { AlertTriangleIcon, ArrowUpRight } from "lucide-react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import {
  GitSyncHeader,
  GitSyncView,
} from "@/components/workspace-sync/git-sync-view"
import {
  formatDocumentTitle,
  useDocumentTitle,
} from "@/hooks/use-document-title"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

export default function WorkspaceGitSyncPage() {
  useDocumentTitle(formatDocumentTitle("Workspace", "Git sync"))
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements()
  const canPush = useScopeCheck("workspace_sync:push")
  const canPull = useScopeCheck("workspace_sync:pull")
  const canReadConnection = useScopeCheck("workspace_sync:read")
  const canUpdateConnection = useScopeCheck("workspace_sync:update")
  const canDeleteConnection = useScopeCheck("workspace_sync:delete")

  if (
    workspaceLoading ||
    entitlementsLoading ||
    canPush === undefined ||
    canPull === undefined ||
    canReadConnection === undefined ||
    canUpdateConnection === undefined ||
    canDeleteConnection === undefined
  ) {
    return <CenteredSpinner />
  }
  if (workspaceError || !workspace) {
    return (
      <div className="container py-8">
        <AlertNotification
          level="error"
          message="Error loading workspace info."
        />
      </div>
    )
  }
  // A failed plan lookup is not a missing plan; don't show the upgrade state.
  if (!hasEntitlementData) {
    return (
      <div className="flex h-full flex-col">
        <GitSyncHeader />
        <div className="flex flex-1 items-center justify-center">
          <EntitlementRequiredEmptyState
            icon={<AlertTriangleIcon className="size-6" />}
            title="Unable to check plan access"
            description="Reload the page to try again."
          >
            <Button
              variant="outline"
              size="sm"
              onClick={() => window.location.reload()}
            >
              Reload
            </Button>
          </EntitlementRequiredEmptyState>
        </div>
      </div>
    )
  }
  if (!hasEntitlement("git_sync")) {
    return (
      <div className="flex h-full flex-col">
        <GitSyncHeader />
        <div className="flex flex-1 items-center justify-center">
          <EntitlementRequiredEmptyState
            title="Upgrade required"
            description="Git sync is unavailable on your current plan."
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
      </div>
    )
  }
  if (
    !canPush &&
    !canPull &&
    !canReadConnection &&
    !canUpdateConnection &&
    !canDeleteConnection
  ) {
    return (
      <div className="flex h-full flex-col">
        <GitSyncHeader />
        <div className="flex flex-1 items-center justify-center text-sm text-muted-foreground">
          You don&apos;t have permission to sync this workspace.
        </div>
      </div>
    )
  }
  return (
    <GitSyncView
      workspace={workspace}
      canPush={canPush}
      canPull={canPull}
      canReadConnection={canReadConnection}
      canUpdateConnection={canUpdateConnection}
      canDeleteConnection={canDeleteConnection}
    />
  )
}
