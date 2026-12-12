"use client"

import { notFound } from "next/navigation"
import type { ReactNode } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { WorkspaceCaseSettings } from "@/components/settings/workspace-case-settings"
import { WorkspaceDeleteSettings } from "@/components/settings/workspace-delete-settings"
import { WorkspaceFilesSettings } from "@/components/settings/workspace-files-settings"
import { WorkspaceGeneralSettings } from "@/components/settings/workspace-general-settings"
import { WorkspaceRuntimeSettings } from "@/components/settings/workspace-runtime-settings"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

function SettingsSection({
  title,
  children,
}: {
  title: string
  children: ReactNode
}) {
  return (
    <section className="space-y-4">
      <h3 className="text-base font-medium">{title}</h3>
      {children}
    </section>
  )
}

/** Workspace general settings: rename, workflows, cases, files and deletion. */
export default function WorkspaceGeneralSettingsPage() {
  const canUpdateWorkspace = useScopeCheck("workspace:update")
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()

  if (canUpdateWorkspace === false) {
    notFound()
  }
  if (canUpdateWorkspace === undefined || workspaceLoading) {
    return <CenteredSpinner />
  }

  return (
    <div className="size-full overflow-auto">
      <div className="container flex max-w-[1000px] flex-col space-y-12 py-8">
        <div className="flex w-full">
          <div className="items-start space-y-3 text-left">
            <h2 className="text-2xl font-semibold tracking-tight">General</h2>
            <p className="text-base text-muted-foreground">
              Manage this workspace's name and defaults.
            </p>
          </div>
        </div>
        {workspaceError || !workspace ? (
          <AlertNotification
            level="error"
            message={
              workspaceError
                ? "Error loading workspace info."
                : "Workspace not found."
            }
          />
        ) : (
          <>
            <SettingsSection title="Rename">
              <WorkspaceGeneralSettings workspace={workspace} />
            </SettingsSection>
            <SettingsSection title="Workflows">
              <WorkspaceRuntimeSettings workspace={workspace} />
            </SettingsSection>
            <SettingsSection title="Cases">
              <WorkspaceCaseSettings workspace={workspace} />
            </SettingsSection>
            <SettingsSection title="Files">
              <WorkspaceFilesSettings workspace={workspace} />
            </SettingsSection>
            <SettingsSection title="Destructive">
              <WorkspaceDeleteSettings workspace={workspace} />
            </SettingsSection>
          </>
        )}
      </div>
    </div>
  )
}
