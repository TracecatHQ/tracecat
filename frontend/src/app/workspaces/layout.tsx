"use client"

import { ReactFlowProvider } from "@xyflow/react"
import { Building2, Check, LogOut, Plus, Shield } from "lucide-react"
import Image from "next/image"
import Link from "next/link"
import { useParams, usePathname, useRouter } from "next/navigation"
import TracecatIcon from "public/icon.png"
import type React from "react"
import { useEffect, useMemo, useState } from "react"
import { ApiError } from "@/client"
import { NoOrganizationAccess } from "@/components/auth/no-organization-access"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { OrganizationBrandingStyle } from "@/components/branding/branding-style"
import { CaseSelectionProvider } from "@/components/cases/case-selection-context"
import { CaseViewHeaderSlotProvider } from "@/components/cases/case-view-header-slot"
import { CommandPalette } from "@/components/command-palette/command-palette"
import { CenteredSpinner } from "@/components/loading/spinner"
import { ControlsHeader } from "@/components/nav/controls-header"
import { DynamicNavbar } from "@/components/nav/dynamic-nav"
import { HeaderActionsSlotProvider } from "@/components/nav/header-actions-slot"
import { NotificationInboxProvider } from "@/components/notifications/notification-inbox-context"
import { SetupTracecatDialog } from "@/components/onboarding/setup-tracecat-dialog"
import { SettingsModal } from "@/components/settings/settings-modal"
import {
  APP_SIDEBAR_RAIL_ONLY_CLASS,
  AppSidebar,
} from "@/components/sidebar/app-sidebar"
import { useAppSidebarStyle } from "@/components/sidebar/app-sidebar-width"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar"
import { useAuth, useAuthActions } from "@/hooks/use-auth"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useFormsAccess } from "@/hooks/use-forms-access"
import { useLandingWorkspace } from "@/hooks/use-landing-workspace"
import {
  useOrganization,
  useOrganizationMemberships,
} from "@/hooks/use-organization"
import { useWorkspaceManager } from "@/lib/hooks"
import { switchOrganization } from "@/lib/organization-navigation"
import {
  getDefaultWorkspaceId,
  hasAnyDefaultWorkspace,
} from "@/lib/user-settings"
import { getWorkspaceLandingPath } from "@/lib/workspace-navigation"
import { AgentPresetDetailProvider } from "@/providers/agent-preset-detail"
import { WorkflowBuilderProvider } from "@/providers/builder"
import { ScopeProvider } from "@/providers/scopes"
import { SkillsStudioProvider } from "@/providers/skills-studio"
import { WorkflowProvider } from "@/providers/workflow"
import { WorkspaceIdProvider } from "@/providers/workspace-id"

const NO_ORG_MEMBERSHIPS_DETAIL = "User has no organization memberships"
const FORM_DEEP_LINK = /^\/workspaces\/[^/]+\/forms\/([^/?#]+)/

function isNoOrgMembershipsError(error: unknown): boolean {
  if (!(error instanceof ApiError)) {
    return false
  }
  const body = error.body
  if (!body || typeof body !== "object") {
    return false
  }
  const detail =
    "detail" in body ? (body as { detail?: unknown }).detail : undefined
  return detail === NO_ORG_MEMBERSHIPS_DETAIL
}

export default function WorkspaceLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const router = useRouter()
  const { user, userIsLoading } = useAuth()
  const {
    workspaces,
    workspacesLoading,
    workspacesError,
    setLastWorkspaceId,
    getLastWorkspaceId,
  } = useWorkspaceManager()
  const { organization, isLoading: organizationLoading } = useOrganization({
    enabled: !userIsLoading && Boolean(user),
  })
  const params = useParams<{
    workspaceId?: string
    workflowId?: string
    skillId?: string
    presetId?: string
  }>()
  const workspaceId = params?.workspaceId
  const workflowId = params?.workflowId
  const skillId = params?.skillId
  const presetId = params?.presetId
  const requestedWorkspaceExists = useMemo(() => {
    if (!workspaceId || !workspaces) {
      return false
    }
    return workspaces.some((workspace) => workspace.id === workspaceId)
  }, [workspaceId, workspaces])
  const pinnedWorkspaceId = useMemo(() => {
    if (!workspaces || workspaces.length === 0 || !organization?.id) {
      return undefined
    }
    const pinned = getDefaultWorkspaceId(user?.settings, organization.id)
    if (pinned && workspaces.some((workspace) => workspace.id === pinned)) {
      return pinned
    }
    return undefined
  }, [organization?.id, user?.settings, workspaces])
  const lastViewedWorkspaceId = useMemo(() => {
    if (!workspaces || workspaces.length === 0) {
      return undefined
    }
    const lastViewed = getLastWorkspaceId()
    if (
      lastViewed &&
      lastViewed.trim().length > 0 &&
      workspaces.some((workspace) => workspace.id === lastViewed)
    ) {
      return lastViewed
    }
    return undefined
  }, [getLastWorkspaceId, workspaces])

  const needsFallbackWorkspace = !workspaceId || !requestedWorkspaceExists
  const waitingForPinnedOrg =
    needsFallbackWorkspace &&
    hasAnyDefaultWorkspace(user?.settings) &&
    organizationLoading &&
    !organization?.id

  // Only needed when the URL names no workspace the user belongs to.
  // `undefined` while the landing workspace is being worked out.
  const fallbackWorkspaceId = useLandingWorkspace({
    workspaces,
    pinnedWorkspaceId,
    lastViewedWorkspaceId,
    enabled: needsFallbackWorkspace && !waitingForPinnedOrg,
  })
  const hasNoOrgMemberships =
    workspacesError && isNoOrgMembershipsError(workspacesError)

  useEffect(() => {
    if (
      workspacesLoading ||
      waitingForPinnedOrg ||
      workspacesError ||
      !workspaceId ||
      requestedWorkspaceExists ||
      !fallbackWorkspaceId
    ) {
      return
    }
    router.replace(getWorkspaceLandingPath(fallbackWorkspaceId))
  }, [
    fallbackWorkspaceId,
    requestedWorkspaceExists,
    router,
    waitingForPinnedOrg,
    workspaceId,
    workspacesError,
    workspacesLoading,
  ])

  useEffect(() => {
    if (!hasNoOrgMemberships || userIsLoading || !user?.isSuperuser) {
      return
    }
    router.replace("/admin")
  }, [hasNoOrgMemberships, router, user?.isSuperuser, userIsLoading])

  // No usable session, e.g. one still waiting on MFA: sign-in routes it.
  const signedOut = !userIsLoading && !user
  useEffect(() => {
    if (!signedOut) {
      return
    }
    const returnUrl = encodeURIComponent(window.location.pathname)
    router.replace(`/sign-in?returnUrl=${returnUrl}`)
  }, [router, signedOut])

  if (signedOut || workspacesLoading || waitingForPinnedOrg) {
    return <CenteredSpinner />
  }
  if (hasNoOrgMemberships) {
    if (userIsLoading || user?.isSuperuser) {
      return <CenteredSpinner />
    }
    return <NoOrganizationAccess />
  }
  if (workspacesError || !workspaces) {
    throw workspacesError
  }

  if (workspaceId && !requestedWorkspaceExists) {
    if (workspaces.length === 0) {
      return (
        <ScopeProvider>
          <NoWorkspaces />
        </ScopeProvider>
      )
    }
    return <CenteredSpinner />
  }

  let selectedWorkspaceId: string
  if (workspaceId) {
    selectedWorkspaceId = workspaceId
  } else if (workspaces.length === 0) {
    return (
      <ScopeProvider>
        <NoWorkspaces />
      </ScopeProvider>
    )
  } else if (fallbackWorkspaceId) {
    // The last-viewed workspace, else the first one the user can read.
    selectedWorkspaceId = fallbackWorkspaceId
  } else {
    return <CenteredSpinner />
  }

  return (
    <WorkspaceIdProvider workspaceId={selectedWorkspaceId}>
      <ScopeProvider>
        {workspaceId && (
          <LastWorkspaceWriter
            workspaceId={workspaceId}
            setLastWorkspaceId={setLastWorkspaceId}
          />
        )}
        {workflowId ? (
          <WorkflowView
            workspaceId={selectedWorkspaceId}
            workflowId={workflowId}
          >
            <WorkspaceChildren workspaceId={selectedWorkspaceId}>
              {children}
            </WorkspaceChildren>
          </WorkflowView>
        ) : skillId ? (
          <SkillsStudioProvider
            workspaceId={selectedWorkspaceId}
            skillId={skillId}
          >
            <WorkspaceChildren workspaceId={selectedWorkspaceId}>
              {children}
            </WorkspaceChildren>
          </SkillsStudioProvider>
        ) : presetId ? (
          <AgentPresetDetailProvider>
            <WorkspaceChildren workspaceId={selectedWorkspaceId}>
              {children}
            </WorkspaceChildren>
          </AgentPresetDetailProvider>
        ) : (
          <WorkspaceChildren workspaceId={selectedWorkspaceId}>
            {children}
          </WorkspaceChildren>
        )}
        <SettingsModal />
        <CommandPalette />
      </ScopeProvider>
    </WorkspaceIdProvider>
  )
}

/**
 * Remember the workspace in the URL as the last one viewed, only for a user
 * who can read it: an intake-only workspace would bounce them to `/forms`.
 */
function LastWorkspaceWriter({
  workspaceId,
  setLastWorkspaceId,
}: {
  workspaceId: string
  setLastWorkspaceId: (id?: string) => void
}) {
  const canReadWorkspace = useScopeCheck("workspace:read")

  useEffect(() => {
    if (canReadWorkspace === true) {
      setLastWorkspaceId(workspaceId)
    }
  }, [canReadWorkspace, setLastWorkspaceId, workspaceId])

  return null
}

function WorkspaceChildren({
  workspaceId,
  children,
}: {
  workspaceId: string
  children: React.ReactNode
}) {
  return (
    <HeaderActionsSlotProvider>
      <CaseViewHeaderSlotProvider>
        <NotificationInboxProvider>
          <WorkspaceChildrenContent workspaceId={workspaceId}>
            {children}
          </WorkspaceChildrenContent>
        </NotificationInboxProvider>
      </CaseViewHeaderSlotProvider>
    </HeaderActionsSlotProvider>
  )
}

function WorkspaceChildrenContent({
  workspaceId,
  children,
}: {
  workspaceId: string
  children: React.ReactNode
}) {
  const params = useParams<{ workflowId?: string }>()
  const router = useRouter()
  const appSidebarStyle = useAppSidebarStyle()
  const canReadWorkspace = useScopeCheck("workspace:read")
  const canViewAgents = useScopeCheck("agent:read")
  const ossSetupEnabled = useBuiltinContentPackEnabled()
  const canReadForms = useScopeCheck("form:read")
  const formsAccess = useFormsAccess()
  const pathname = usePathname()
  // Intake-only users (`form:read` without `workspace:read`) belong on the
  // requester pages, and a form's builder link maps to its requester page.
  // Nothing happens while a scope or the flag loads, or with the flag off.
  let intakePath: string | null = null
  if (
    canReadWorkspace === false &&
    canReadForms === true &&
    (formsAccess === "enabled" || formsAccess === "locked")
  ) {
    const formId = pathname?.match(FORM_DEEP_LINK)?.[1]
    intakePath = formId ? `/forms/${formId}` : "/forms"
  }

  useEffect(() => {
    if (intakePath) {
      router.replace(intakePath)
    }
  }, [intakePath, router])

  const isWorkflowBuilder = !!params?.workflowId
  const casesPath = `/workspaces/${workspaceId}/cases`
  const isCasesPage =
    pathname === casesPath || pathname?.startsWith(`${casesPath}/`)
  const isSessionsPage = pathname?.includes("/sessions")
  const isTablesPage = Boolean(pathname?.match(/\/tables(\/|$)/))
  const isSettingsPage = pathname?.includes("/settings")
  const isOrganizationPage = pathname?.includes("/organization")

  if (canReadWorkspace === undefined) {
    return <CenteredSpinner />
  }

  if (canReadWorkspace === false) {
    // An intake-only user is on their way to `/forms`. Hold the spinner
    // while the Forms flag loads too, so access denied does not flash.
    if (intakePath || (canReadForms === true && formsAccess === "loading")) {
      return <CenteredSpinner />
    }
    return <WorkspaceAccessDenied />
  }

  // Use old navbar for workflow builder
  if (isWorkflowBuilder) {
    return (
      <div className="no-scrollbar flex h-screen max-h-screen flex-col overflow-hidden">
        <DynamicNavbar />
        <div className="grow overflow-auto">{children}</div>
      </div>
    )
  }

  // Settings and organization pages have their own sidebars
  if (isSettingsPage || isOrganizationPage) {
    return <>{children}</>
  }

  // Cases, Sessions, Tables, Forms and the inbox render their own inset and
  // side panels. The app sidebar stays here, outside the route loading boundary,
  // so it is not unmounted while those segments load.
  const routeOwnsInset =
    isCasesPage ||
    isSessionsPage ||
    isTablesPage ||
    Boolean(pathname?.match(/\/forms(\/|$)/)) ||
    Boolean(pathname?.match(/\/inbox(\/|$)/))

  return (
    <SidebarProvider
      style={appSidebarStyle}
      className={APP_SIDEBAR_RAIL_ONLY_CLASS}
    >
      <OrganizationBrandingStyle />
      <AppSidebar />
      {canViewAgents === true && ossSetupEnabled && (
        <SetupTracecatDialog workspaceId={workspaceId} />
      )}
      {routeOwnsInset ? (
        children
      ) : (
        <SidebarInset>
          <CaseSelectionProvider>
            <div className="flex h-full flex-1 flex-col">
              <ControlsHeader />
              <div className="min-h-0 flex-1 overflow-y-auto">{children}</div>
            </div>
          </CaseSelectionProvider>
        </SidebarInset>
      )}
    </SidebarProvider>
  )
}

function WorkspaceAccessDenied() {
  const router = useRouter()

  return (
    <main className="container flex size-full max-w-[400px] flex-col items-center justify-center space-y-4">
      <Image src={TracecatIcon} alt="Tracecat" className="mb-4 size-16" />
      <h1 className="text-2xl font-semibold tracking-tight">Access denied</h1>
      <span className="text-center text-muted-foreground">
        You don&apos;t have permission to access this workspace.
      </span>
      <Button variant="outline" onClick={() => router.replace("/workspaces")}>
        Back to workspaces
      </Button>
    </main>
  )
}

function WorkflowView({
  children,
  workspaceId,
  workflowId,
}: {
  children: React.ReactNode
  workspaceId: string
  workflowId: string
}) {
  return (
    // Remount per workflow so builder state (selected node, drafts, canvas)
    // from the previous workflow never leaks into the next one.
    <WorkflowProvider
      key={workflowId}
      workspaceId={workspaceId}
      workflowId={workflowId}
    >
      <ReactFlowProvider>
        <WorkflowBuilderProvider>{children}</WorkflowBuilderProvider>
      </ReactFlowProvider>
    </WorkflowProvider>
  )
}

function NoWorkspaces() {
  const { user } = useAuth()
  const { logout } = useAuthActions()
  const { organization: activeOrganization } = useOrganization()
  const { organizations } = useOrganizationMemberships()
  const canCreateWorkspaceScope = useScopeCheck("workspace:create")
  const canReadOrganizationWorkspaces = useScopeCheck("org:workspace:read")
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements()
  const { createWorkspace } = useWorkspaceManager()
  const router = useRouter()
  const [isCreating, setIsCreating] = useState(false)
  const canCreateWorkspace =
    canCreateWorkspaceScope === true &&
    (canReadOrganizationWorkspaces === true ||
      (hasEntitlementData &&
        !entitlementsLoading &&
        hasEntitlement("multi_workspace")))

  const handleLogout = async () => {
    await logout()
  }

  const handleCreateWorkspace = async () => {
    if (!canCreateWorkspace) return

    setIsCreating(true)
    try {
      const workspace = await createWorkspace({ name: "New Workspace" })
      router.replace(getWorkspaceLandingPath(workspace.id))
    } catch (error) {
      console.error("Error creating workspace", error)
      setIsCreating(false)
    }
  }

  return (
    <main className="container flex size-full max-w-[400px] flex-col items-center justify-center space-y-4">
      <Image src={TracecatIcon} alt="Tracecat" className="mb-4 size-16" />
      <h1 className="text-2xl font-semibold tracking-tight">No workspaces</h1>
      <span className="text-center text-muted-foreground">
        {canCreateWorkspace
          ? "There are no workspaces yet. Create one to get started."
          : "You are not a member of any workspace. Please contact your administrator."}
      </span>
      <div className="flex gap-2">
        {canCreateWorkspace && (
          <Button
            variant="default"
            onClick={handleCreateWorkspace}
            disabled={isCreating}
          >
            <Plus className="mr-2 size-4" />
            <span>{isCreating ? "Creating..." : "Create workspace"}</span>
          </Button>
        )}
        {user?.isSuperuser && (
          <Button variant="outline" asChild>
            <Link href="/admin">
              <Shield className="mr-2 size-4" />
              <span>Admin</span>
            </Link>
          </Button>
        )}
        {organizations && organizations.length > 1 && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="outline">
                <Building2 className="mr-2 size-4" />
                <span>Switch organization</span>
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="center" className="min-w-[220px]">
              <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
                Organizations
              </DropdownMenuLabel>
              {organizations.map((org) => {
                const isActive = org.id === activeOrganization?.id
                return (
                  <DropdownMenuItem
                    key={org.id}
                    onSelect={() => {
                      if (!isActive) {
                        switchOrganization(org.id)
                      }
                    }}
                    className="flex items-center justify-between gap-2 text-xs"
                  >
                    <span className="truncate">{org.name}</span>
                    {isActive && (
                      <Check className="size-3.5 shrink-0 text-muted-foreground" />
                    )}
                  </DropdownMenuItem>
                )
              })}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
        <Button variant="outline" onClick={handleLogout}>
          <LogOut className="mr-2 size-4" />
          <span>Logout</span>
        </Button>
      </div>
    </main>
  )
}
