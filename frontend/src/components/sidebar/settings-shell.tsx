"use client"

import type { ReactNode } from "react"
import { useMemo } from "react"
import { CenteredSpinner } from "@/components/loading/spinner"
import { HeaderActionsSlotProvider } from "@/components/nav/header-actions-slot"
import {
  APP_SIDEBAR_RAIL_ONLY_CLASS,
  AppSidebar,
  SettingsSidebar,
} from "@/components/sidebar/app-sidebar"
import { useAppSidebarStyle } from "@/components/sidebar/app-sidebar-width"
import { SettingsHeader } from "@/components/sidebar/settings-header"
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar"
import { useLandingWorkspace } from "@/hooks/use-landing-workspace"
import { useWorkspaceManager } from "@/lib/hooks"
import { ScopeProvider } from "@/providers/scopes"
import { WorkspaceIdProvider } from "@/providers/workspace-id"

/**
 * Shell for the organization and platform settings routes. It keeps the app
 * sidebar of the last-viewed workspace on screen, so settings are one section
 * of the same navigation. A user with no workspace gets the same rail with only the Settings panel.
 */
export function SettingsShell({ children }: { children: ReactNode }) {
  const appSidebarStyle = useAppSidebarStyle()
  const { workspaces, workspacesLoading, getLastWorkspaceId } =
    useWorkspaceManager()
  const lastViewedWorkspaceId = useMemo(() => {
    const lastViewed = getLastWorkspaceId()
    return workspaces?.some((workspace) => workspace.id === lastViewed)
      ? lastViewed
      : undefined
  }, [getLastWorkspaceId, workspaces])
  const hasWorkspaces = (workspaces?.length ?? 0) > 0
  // `undefined` while the scan for a readable workspace is running.
  const workspaceId = useLandingWorkspace({
    workspaces,
    lastViewedWorkspaceId,
    enabled: hasWorkspaces,
  })

  if (workspacesLoading || (hasWorkspaces && workspaceId === undefined)) {
    return <CenteredSpinner />
  }

  const content = (
    <HeaderActionsSlotProvider>
      <SidebarInset>
        <div className="flex h-full flex-1 flex-col">
          <SettingsHeader />
          <div className="min-h-0 flex-1">{children}</div>
        </div>
      </SidebarInset>
    </HeaderActionsSlotProvider>
  )

  if (workspaceId === undefined) {
    return (
      <SidebarProvider
        style={appSidebarStyle}
        className={APP_SIDEBAR_RAIL_ONLY_CLASS}
      >
        <SettingsSidebar />
        {content}
      </SidebarProvider>
    )
  }

  return (
    <SidebarProvider
      style={appSidebarStyle}
      className={APP_SIDEBAR_RAIL_ONLY_CLASS}
    >
      {/* The sidebar's workspace pages are gated on that workspace's scopes. */}
      <WorkspaceIdProvider workspaceId={workspaceId}>
        <ScopeProvider>
          <AppSidebar showSetup={false} />
        </ScopeProvider>
      </WorkspaceIdProvider>
      {content}
    </SidebarProvider>
  )
}
