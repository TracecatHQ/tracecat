"use client"

import { CircleCheck, Plus } from "lucide-react"
import Link from "next/link"
import { useRouter } from "next/navigation"
import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  getScopeInitials,
  PinDefaultButton,
} from "@/components/nav/scope-breadcrumb"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { useAppVersion } from "@/hooks/use-branding"
import { useEntitlements } from "@/hooks/use-entitlements"
import {
  useOrganization,
  useOrganizationMemberships,
} from "@/hooks/use-organization"
import { useUserDefaults } from "@/hooks/use-user-defaults"
import { useWorkspaceManager } from "@/lib/hooks"
import { switchOrganization } from "@/lib/organization-navigation"
import { cn } from "@/lib/utils"
import { getWorkspaceLandingPath } from "@/lib/workspace-navigation"

export function AppMenu({ workspaceId }: { workspaceId: string }) {
  const router = useRouter()
  const { workspaces, createWorkspace } = useWorkspaceManager()
  const { organization: activeOrganization } = useOrganization()
  const { organizations } = useOrganizationMemberships()
  const {
    defaultOrganizationId,
    getPinnedWorkspaceId,
    setDefaultOrganization,
    setDefaultWorkspace,
    isUpdating: isUpdatingDefaults,
  } = useUserDefaults()
  const canCreateWorkspace = useScopeCheck("workspace:create")
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements()
  const [menuOpen, setMenuOpen] = useState(false)
  const { version: appVersion } = useAppVersion({ enabled: menuOpen })
  const [dialogOpen, setDialogOpen] = useState(false)
  const [workspaceName, setWorkspaceName] = useState("")
  const [isCreating, setIsCreating] = useState(false)

  const activeWorkspace = workspaces?.find((ws) => ws.id === workspaceId)
  const showOrganizationSelector = (organizations?.length ?? 0) > 1
  const showWorkspacePinControls =
    (workspaces?.length ?? 0) > 1 && Boolean(activeOrganization?.id)
  const pinnedWorkspaceId = getPinnedWorkspaceId(activeOrganization?.id)
  const canCreateAdditionalWorkspace =
    canCreateWorkspace === true &&
    hasEntitlementData &&
    !entitlementsLoading &&
    hasEntitlement("multi_workspace")

  const handleCreateWorkspace = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!canCreateAdditionalWorkspace || !workspaceName.trim()) return

    setIsCreating(true)
    try {
      const newWorkspace = await createWorkspace({ name: workspaceName.trim() })
      setDialogOpen(false)
      setWorkspaceName("")
      // Navigate to the new workspace
      router.push(getWorkspaceLandingPath(newWorkspace.id))
    } catch (error) {
      console.error("Failed to create workspace:", error)
    } finally {
      setIsCreating(false)
    }
  }

  const handleSelectOrganization = (organizationId: string) => {
    if (organizationId === activeOrganization?.id) {
      return
    }
    switchOrganization(organizationId)
  }

  return (
    <>
      <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            aria-label={activeWorkspace?.name || "Select workspace"}
            className="flex size-8 items-center justify-center rounded-md outline-none transition-colors hover:bg-sidebar-accent focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring data-[state=open]:bg-sidebar-accent"
          >
            <img src="/icon.png" alt="Tracecat" className="size-6" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          className="min-w-[220px] max-h-[50vh] rounded-lg flex flex-col gap-1 overflow-y-auto"
          align="start"
          side="right"
          sideOffset={4}
        >
          <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
            Workspaces
          </DropdownMenuLabel>
          {workspaces?.map((workspace) => {
            const isActive = workspace.id === workspaceId
            const isPinned = workspace.id === pinnedWorkspaceId
            return (
              <div
                key={workspace.id}
                className={cn(
                  "group/item flex items-center rounded-sm transition-colors hover:bg-accent focus-within:bg-accent",
                  isActive && "bg-foreground/5 dark:bg-foreground/10"
                )}
              >
                <DropdownMenuItem asChild>
                  <Link
                    href={getWorkspaceLandingPath(workspace.id)}
                    className="flex min-w-0 flex-1 items-center gap-2 bg-transparent py-1 pl-2 pr-1 focus:bg-transparent"
                  >
                    <div className="flex size-6 shrink-0 items-center justify-center rounded-md bg-muted text-[10px]">
                      {getScopeInitials(workspace.name)}
                    </div>
                    <span className="min-w-0 flex-1 truncate">
                      {workspace.name}
                    </span>
                    {isActive && (
                      <CircleCheck className="ml-auto size-4 shrink-0" />
                    )}
                  </Link>
                </DropdownMenuItem>
                {showWorkspacePinControls && activeOrganization?.id && (
                  <PinDefaultButton
                    pinned={isPinned}
                    disabled={isUpdatingDefaults}
                    label={
                      isPinned
                        ? `Unpin ${workspace.name} as default workspace`
                        : `Pin ${workspace.name} as default workspace`
                    }
                    tooltip={
                      isPinned
                        ? "Default workspace (click to unpin)"
                        : "Pin as default workspace"
                    }
                    onToggle={() => {
                      void setDefaultWorkspace(
                        activeOrganization.id,
                        isPinned ? null : workspace.id
                      )
                    }}
                  />
                )}
              </div>
            )
          })}
          {canCreateAdditionalWorkspace && (
            <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
              <DialogTrigger asChild>
                <DropdownMenuItem
                  className="gap-2 py-1 px-2"
                  onSelect={(e) => {
                    e.preventDefault()
                    setDialogOpen(true)
                  }}
                >
                  <div className="flex size-6 items-center justify-center rounded-md border bg-background">
                    <Plus className="size-4" />
                  </div>
                  <div className="font-medium text-muted-foreground">
                    Create workspace
                  </div>
                </DropdownMenuItem>
              </DialogTrigger>
              <DialogContent size="sm" className="sm:max-w-[425px]">
                <DialogHeader>
                  <DialogTitle>Create workspace</DialogTitle>
                  <DialogDescription>
                    Workspaces are isolated environments where a team can work
                    on cases, automations, and credentials.
                  </DialogDescription>
                </DialogHeader>
                <form
                  onSubmit={handleCreateWorkspace}
                  className="flex min-h-0 flex-1 flex-col"
                >
                  <DialogBody>
                    <div className="grid gap-4">
                      <div className="grid gap-2">
                        <Label htmlFor="workspace-name">Workspace name</Label>
                        <Input
                          id="workspace-name"
                          value={workspaceName}
                          onChange={(e) => setWorkspaceName(e.target.value)}
                          placeholder="My workspace"
                          disabled={isCreating}
                        />
                      </div>
                    </div>
                  </DialogBody>
                  <DialogFooter>
                    <Button
                      size="sm"
                      type="submit"
                      disabled={isCreating || !workspaceName.trim()}
                    >
                      {isCreating ? "Creating..." : "Create workspace"}
                    </Button>
                  </DialogFooter>
                </form>
              </DialogContent>
            </Dialog>
          )}

          {showOrganizationSelector && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
                Organizations
              </DropdownMenuLabel>
              {organizations?.map((organization) => {
                const isActive = organization.id === activeOrganization?.id
                const isPinned = organization.id === defaultOrganizationId
                return (
                  <div
                    key={organization.id}
                    className={cn(
                      "group/item flex items-center rounded-sm transition-colors hover:bg-accent focus-within:bg-accent",
                      isActive && "bg-foreground/5 dark:bg-foreground/10"
                    )}
                  >
                    <DropdownMenuItem
                      className="flex min-w-0 flex-1 items-center gap-2 bg-transparent py-1 pl-2 pr-1 focus:bg-transparent"
                      onSelect={() => handleSelectOrganization(organization.id)}
                    >
                      <div className="flex size-6 shrink-0 items-center justify-center rounded-md bg-muted text-[10px]">
                        {getScopeInitials(organization.name)}
                      </div>
                      <span className="min-w-0 flex-1 truncate">
                        {organization.name}
                      </span>
                      {isActive && (
                        <CircleCheck className="ml-auto size-4 shrink-0" />
                      )}
                    </DropdownMenuItem>
                    <PinDefaultButton
                      pinned={isPinned}
                      disabled={isUpdatingDefaults}
                      label={
                        isPinned
                          ? `Unpin ${organization.name} as default organization`
                          : `Pin ${organization.name} as default organization`
                      }
                      tooltip={
                        isPinned
                          ? "Default on sign-in (click to unpin)"
                          : "Pin as default organization"
                      }
                      onToggle={() => {
                        void setDefaultOrganization(
                          isPinned ? null : organization.id,
                          activeOrganization?.id
                        )
                      }}
                    />
                  </div>
                )
              })}
            </>
          )}

          {appVersion && <DropdownMenuSeparator />}
          {appVersion && (
            <div className="px-2 pb-1 pt-0.5 text-[11px] text-muted-foreground">
              Tracecat v{appVersion}
            </div>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    </>
  )
}
