import { render, screen } from "@testing-library/react"
import { AppSidebar } from "@/components/sidebar/app-sidebar"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"

let scopes: Record<string, boolean | undefined> = {}
let entitlements: string[] = []
let pathname = "/workspaces/workspace-1/workflows"
let isSuperuser = false
const openSettingsModal = jest.fn()

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) => flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))
jest.mock("next/navigation", () => ({
  usePathname: () => pathname,
  useSearchParams: () => new URLSearchParams(),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string | undefined, anyOf?: string[]) =>
    scope === undefined
      ? (anyOf ?? []).some((s) => scopes[s] === true)
      : scopes[scope],
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) => entitlements.includes(key),
    hasEntitlementData: true,
    isLoading: false,
  }),
}))
jest.mock("@/hooks/use-forms-access", () => ({
  useFormsAccess: () => "enabled",
}))
jest.mock("@/hooks/use-pending-approvals-count", () => ({
  usePendingApprovalsCount: () => ({ data: 0 }),
}))
jest.mock("@/components/notifications/inbox-nav-item", () => ({
  InboxNavItem: () => null,
}))
jest.mock("@/hooks/use-case-views", () => ({
  useCaseViews: () => ({ pinned: [] }),
}))
jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: () => ({ contentPack: undefined }),
}))
jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({
    appInfo: { ee_multi_tenant: false },
    appInfoIsLoading: false,
  }),
}))
jest.mock("@/components/onboarding/setup-tracecat-dialog", () => ({
  SetupTracecatDialog: () => null,
  useSetupTracecat: () => ({
    step: null,
    connectId: null,
    open: jest.fn(),
    close: jest.fn(),
  }),
}))
let pinnedSessionViews: { id: string; name: string }[] = []
jest.mock("@/hooks/use-saved-views", () => ({
  ALL_SAVED_VIEWS_PARAM: "all",
  SAVED_VIEW_PARAM: "view",
  useSavedViews: (resource: string) => ({
    pinned: resource === "sessions" ? pinnedSessionViews : [],
  }),
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({ workspace: undefined }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/components/sidebar/app-menu", () => ({
  AppMenu: () => null,
}))
jest.mock("@/config/site", () => ({
  siteConfig: { links: { docs: "https://docs.example.com" } },
}))
jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({
    user: { email: "user@example.com", firstName: "User", isSuperuser },
  }),
}))
jest.mock("@/components/settings/settings-modal-context", () => ({
  useSettingsModal: () => ({ setOpen: openSettingsModal }),
}))
jest.mock("@/components/agents/external-channels/agents-channels-href", () => ({
  useAgentsChannelsHref: (workspaceId: string) =>
    `/workspaces/${workspaceId}/agents/channels`,
}))
jest.mock("@/components/sidebar/notifications-panel", () => ({
  NotificationsFilterMenu: () => (
    <button type="button" aria-label="Filter notifications" />
  ),
  NotificationsPanel: () => <div data-testid="notifications-panel" />,
}))
jest.mock("@/components/sidebar/tables-panel", () => ({
  TablesFilterMenu: () => <button type="button" aria-label="Filter tables" />,
  TablesPanel: ({ workspaceId }: { workspaceId: string }) => (
    <div data-testid="tables-panel" data-workspace-id={workspaceId} />
  ),
  useTablesPanelState: () => ({
    sortField: "name",
    setSortField: jest.fn(),
    sortDirection: "asc",
    setSortDirection: jest.fn(),
    folderFilter: "all",
    setFolderFilter: jest.fn(),
  }),
}))

beforeAll(() => {
  window.matchMedia = jest.fn().mockReturnValue({
    matches: false,
    addEventListener: jest.fn(),
    removeEventListener: jest.fn(),
  })
})

beforeEach(() => {
  scopes = { "workflow:read": true, "trigger:read": true }
  entitlements = []
  pinnedSessionViews = []
  pathname = "/workspaces/workspace-1/workflows"
  isSuperuser = false
  openSettingsModal.mockClear()
})

function renderSidebar() {
  return render(
    <TooltipProvider>
      <SidebarProvider>
        <AppSidebar />
      </SidebarProvider>
    </TooltipProvider>
  )
}

describe("AppSidebar Triggers item", () => {
  it("is shown to an org without the object storage entitlement", () => {
    renderSidebar()

    expect(screen.getByRole("link", { name: "Triggers" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/triggers"
    )
  })

  it("is hidden from a user without trigger:read", () => {
    scopes["trigger:read"] = false
    entitlements = ["object_triggers"]

    renderSidebar()

    expect(screen.getByRole("link", { name: "Automate" })).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: "Triggers" })
    ).not.toBeInTheDocument()
  })
})

describe("AppSidebar Sessions item", () => {
  it("links to sessions and lists pinned session views under it", () => {
    scopes["agent:read"] = true
    pathname = "/workspaces/workspace-1/sessions"
    pinnedSessionViews = [
      { id: "approval_required", name: "Approval required" },
    ]

    renderSidebar()

    expect(screen.getByRole("link", { name: "Sessions" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/sessions"
    )
    expect(
      screen.getByRole("link", { name: "Approval required" })
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/sessions?view=approval_required"
    )
    expect(screen.queryByRole("link", { name: "Inbox" })).toBeNull()
  })
})

describe("AppSidebar rail and panel", () => {
  it("lists only sections the user can open, linking to their first page", () => {
    scopes["case:read"] = true

    renderSidebar()

    expect(screen.getByRole("link", { name: "Automate" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/workflows"
    )
    expect(screen.getByRole("link", { name: "Cases" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/cases"
    )
    expect(screen.queryByRole("link", { name: "Configure" })).toBeNull()
    expect(screen.queryByRole("link", { name: "Settings" })).toBeNull()
  })

  it("shows the case settings pages in the cases panel", () => {
    scopes["case:read"] = true
    pathname = "/workspaces/workspace-1/cases/dropdowns"

    renderSidebar()

    expect(screen.getByText("Settings")).toBeInTheDocument()
    for (const [name, path] of [
      ["Fields", "custom-fields"],
      ["Dropdowns", "dropdowns"],
      ["Closure", "closure-requirements"],
      ["Durations", "durations"],
    ]) {
      expect(screen.getByRole("link", { name })).toHaveAttribute(
        "href",
        `/workspaces/workspace-1/cases/${path}`
      )
    }
    expect(screen.getByRole("link", { name: "Dropdowns" })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.queryByRole("link", { name: "Tags" })).toBeNull()
  })

  it("shows integrations to secret readers without integration read", () => {
    scopes["secret:read"] = true
    pathname = "/workspaces/workspace-1/secrets"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Secrets" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/secrets"
    )
    expect(screen.getByRole("link", { name: "Secrets" })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.getByRole("link", { name: "Integrations" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/integrations"
    )
  })

  it("lists channels in the agents panel", () => {
    scopes["agent:read"] = true
    pathname = "/workspaces/workspace-1/agents/channels"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Channels" })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(
      screen.getAllByRole("link", { name: "Agents" }).at(-1)
    ).toHaveAttribute("data-active", "false")
  })

  it("opens workspace settings pages from the rail", () => {
    scopes["workspace:member:read"] = true
    scopes["workspace:read"] = true
    pathname = "/workspaces/workspace-1/members"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/members"
    )
    expect(screen.getByRole("link", { name: "Members" })).toBeInTheDocument()
  })

  it("lists workspace settings only for a user who can update the workspace", () => {
    scopes["workspace:member:read"] = true
    scopes["workspace:read"] = true
    pathname = "/workspaces/workspace-1/members"

    const getSettingsLink = (href: string) => {
      const settingsPanel = screen.getByRole("heading", {
        name: "Settings",
      }).parentElement?.parentElement
      return (
        settingsPanel?.querySelector<HTMLAnchorElement>(`a[href="${href}"]`) ??
        null
      )
    }

    const { unmount } = renderSidebar()
    for (const href of [
      "/workspaces/workspace-1/general",
      "/workspaces/workspace-1/general/workflows",
      "/workspaces/workspace-1/general/cases",
      "/workspaces/workspace-1/general/views",
      "/workspaces/workspace-1/general/files",
    ]) {
      expect(getSettingsLink(href)).toBeNull()
    }
    unmount()

    scopes["workspace:update"] = true
    renderSidebar()
    for (const [title, href] of [
      ["Details", "/workspaces/workspace-1/general"],
      ["Workflows", "/workspaces/workspace-1/general/workflows"],
      ["Cases", "/workspaces/workspace-1/general/cases"],
      ["Views", "/workspaces/workspace-1/general/views"],
      ["Files", "/workspaces/workspace-1/general/files"],
    ]) {
      expect(getSettingsLink(href)).toHaveTextContent(title)
    }
  })

  it("groups workspace settings by Access and General in the requested order", () => {
    scopes["workspace:update"] = true
    scopes["workspace:member:read"] = true
    scopes["workspace:service_account:read"] = true
    scopes["workspace:read"] = true
    scopes["tunnel:read"] = true
    entitlements = ["service_accounts"]
    pathname = "/workspaces/workspace-1/general"

    renderSidebar()

    const settingsPanel = screen.getByRole("heading", {
      name: "Settings",
    }).parentElement?.parentElement
    const labels = Array.from(
      settingsPanel?.querySelectorAll('[data-sidebar="group-label"]') ?? []
    ).map((el) => el.textContent)
    expect(labels.slice(0, 3)).toEqual(["Workspace", "Access", "General"])

    const workspaceSettingsLinks = Array.from(
      settingsPanel?.querySelectorAll<HTMLAnchorElement>(
        'a[href^="/workspaces/workspace-1/"]'
      ) ?? []
    ).map((link) => link.getAttribute("href"))
    expect(workspaceSettingsLinks).toEqual([
      "/workspaces/workspace-1/members",
      "/workspaces/workspace-1/service-accounts",
      "/workspaces/workspace-1/mcp",
      "/workspaces/workspace-1/general",
      "/workspaces/workspace-1/general/workflows",
      "/workspaces/workspace-1/general/cases",
      "/workspaces/workspace-1/general/views",
      "/workspaces/workspace-1/general/files",
      "/workspaces/workspace-1/tunnels",
    ])
  })

  it("has no panel for a single-page section", () => {
    scopes["workspace_sync:read"] = true
    entitlements = ["git_sync"]
    pathname = "/workspaces/workspace-1/git-sync"

    renderSidebar()

    expect(screen.getAllByRole("link", { name: "Git sync" })).toHaveLength(1)
    expect(screen.queryByRole("button", { name: "Collapse panel" })).toBeNull()
  })

  it("opens the account dialog from the avatar", () => {
    renderSidebar()

    screen.getByRole("button", { name: "Account settings" }).click()
    expect(openSettingsModal).toHaveBeenCalledWith(true)
  })

  it("groups workspace, organization and platform settings in one panel", () => {
    scopes["workspace:member:read"] = true
    scopes["org:update"] = true
    scopes["org:member:read"] = true
    isSuperuser = true
    pathname = "/organization/members"

    renderSidebar()

    for (const heading of ["Workspace", "Organization", "Platform"]) {
      expect(screen.getByText(heading)).toBeInTheDocument()
    }
    const [workspaceMembers, organizationMembers] = screen.getAllByRole(
      "link",
      { name: "Members" }
    )
    expect(workspaceMembers).toHaveAttribute("data-active", "false")
    expect(organizationMembers).toHaveAttribute("data-active", "true")
    expect(screen.getByRole("link", { name: "Organizations" })).toHaveAttribute(
      "href",
      "/admin/organizations"
    )
    expect(screen.queryByRole("link", { name: "Admin" })).toBeNull()
  })

  it("hides organization and platform settings from a workspace member", () => {
    scopes["workspace:member:read"] = true
    scopes["workspace:read"] = true
    pathname = "/workspaces/workspace-1/members"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Members" })).toBeInTheDocument()
    expect(screen.queryByText("Organization")).toBeNull()
    expect(screen.queryByText("Platform")).toBeNull()
    expect(screen.queryByRole("link", { name: "Organizations" })).toBeNull()
  })

  it("places Response in Automate instead of Cases", () => {
    scopes["workflow:read"] = true
    scopes["org:registry:read"] = true
    scopes["case:read"] = true
    pathname = "/workspaces/workspace-1/response-actions"

    renderSidebar()

    const automatePanel = screen.getByRole("heading", {
      name: "Automate",
    }).parentElement?.parentElement
    const labels = Array.from(automatePanel?.querySelectorAll("a") ?? []).map(
      (link) => link.textContent
    )
    expect(labels).toEqual(["Workflows", "Triggers", "Response"])
    expect(screen.getByRole("link", { name: "Response" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/response-actions"
    )
    expect(screen.getByRole("link", { name: "Response" })).toHaveAttribute(
      "data-active",
      "true"
    )
  })

  it("places Actions in Configure under Integrations", () => {
    scopes["org:registry:read"] = true
    scopes["integration:read"] = true
    pathname = "/workspaces/workspace-1/actions"

    renderSidebar()

    const configurePanel = screen.getByRole("heading", {
      name: "Configure",
    }).parentElement?.parentElement
    const labels = Array.from(configurePanel?.querySelectorAll("a") ?? []).map(
      (link) => link.textContent
    )
    expect(labels).toEqual(["Integrations", "Actions"])
    expect(screen.getByRole("link", { name: "Actions" })).toHaveAttribute(
      "data-active",
      "true"
    )
  })

  it("labels Response runs as Response in Monitor", () => {
    scopes["workflow:read"] = true
    pathname = "/workspaces/workspace-1/response-runs"

    renderSidebar()

    expect(screen.getByRole("heading", { name: "Monitor" })).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Response" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/response-runs"
    )
    expect(screen.getByRole("link", { name: "Response" })).toHaveAttribute(
      "data-active",
      "true"
    )
  })

  it("renders Tables as a primary rail section with the tables panel, not in Configure", () => {
    scopes["table:read"] = true
    scopes["secret:read"] = true
    pathname = "/workspaces/workspace-1/tables"

    const { unmount } = renderSidebar()

    expect(screen.getByRole("link", { name: "Tables" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/tables"
    )
    expect(screen.getByRole("heading", { name: "Tables" })).toBeInTheDocument()
    expect(screen.getByTestId("tables-panel")).toHaveAttribute(
      "data-workspace-id",
      "workspace-1"
    )
    unmount()

    pathname = "/workspaces/workspace-1/secrets"
    renderSidebar()
    const configurePanel = screen.getByRole("heading", {
      name: "Configure",
    }).parentElement?.parentElement
    expect(
      configurePanel?.querySelector('a[href="/workspaces/workspace-1/tables"]')
    ).toBeNull()
  })

  it("shows only SCIM to a SCIM-only administrator", () => {
    scopes["org:scim:manage"] = true
    entitlements = ["rbac_addons"]
    pathname = "/organization/settings/scim"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute(
      "href",
      "/organization/settings/scim"
    )
  })

  it("shows platform settings to a superuser without organization access", () => {
    isSuperuser = true
    pathname = "/admin/users"

    renderSidebar()

    expect(screen.getByRole("link", { name: "Users" })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.queryByText("Organization")).toBeNull()
  })

  it("groups organization settings into nested subgroups including Custom registry", () => {
    scopes["org:update"] = true
    scopes["org:member:read"] = true
    scopes["org:settings:read"] = true
    scopes["org:secret:read"] = true
    scopes["org:vcs:read"] = true
    scopes["org:scim:manage"] = true
    pathname = "/organization/settings/custom-registry"

    renderSidebar()

    const labels = Array.from(
      document.querySelectorAll('[data-sidebar="group-label"]')
    ).map((el) => el.textContent)
    expect(labels).toEqual([
      "Organization",
      "Access",
      "General",
      "Security",
      "Custom registry",
      "Agent",
    ])
    expect(screen.getByRole("link", { name: "Repository" })).toHaveAttribute(
      "href",
      "/organization/settings/custom-registry"
    )
    expect(screen.getByRole("link", { name: "Repository" })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.getByRole("link", { name: "Versions" })).toHaveAttribute(
      "href",
      "/organization/settings/custom-registry/versions"
    )
    expect(screen.getByRole("link", { name: "Configuration" })).toHaveAttribute(
      "href",
      "/organization/settings/agent"
    )
    expect(screen.getByRole("link", { name: "Telemetry" })).toHaveAttribute(
      "href",
      "/organization/settings/agent/telemetry"
    )
  })

  it("orders the organization Security subgroup as MFA, Secret stores, Audit logs, and IP allowlist", () => {
    scopes["org:update"] = true
    scopes["org:member:read"] = true
    scopes["org:settings:read"] = true
    scopes["org:secret:read"] = true
    pathname = "/organization/settings/custom-registry"

    renderSidebar()

    const securityLinks = [
      "/organization/settings/mfa",
      "/organization/settings/secret-stores",
      "/organization/settings/audit",
      "/organization/settings/security",
    ]
    const renderedLinks = Array.from(document.querySelectorAll("a")).map(
      (link) => link.getAttribute("href")
    )
    expect(
      renderedLinks.filter(
        (href): href is string => href !== null && securityLinks.includes(href)
      )
    ).toEqual(securityLinks)
    expect(screen.getByRole("link", { name: "MFA" })).toHaveAttribute(
      "href",
      "/organization/settings/mfa"
    )
  })

  it("omits empty organization subgroups when scopes are missing", () => {
    scopes["org:update"] = true
    scopes["org:member:read"] = true
    pathname = "/organization/members"

    renderSidebar()

    expect(screen.getByText("Organization")).toBeInTheDocument()
    expect(screen.getByText("Access")).toBeInTheDocument()
    expect(screen.queryByText("Security")).toBeNull()
    expect(screen.queryByText("General")).toBeNull()
    expect(screen.queryByText("Agent")).toBeNull()
    expect(screen.queryByText("Custom registry")).toBeNull()
  })

  it("renders the notifications panel in the sidebar on the inbox route", () => {
    pathname = "/workspaces/workspace-1/inbox"

    const { container } = renderSidebar()

    expect(
      screen.getByRole("heading", { name: "Notifications", level: 2 })
    ).toBeInTheDocument()
    expect(screen.getByTestId("notifications-panel")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Filter notifications" })
    ).toBeInTheDocument()
    expect(container.querySelector("[data-rail-only]")).toHaveAttribute(
      "data-rail-only",
      "false"
    )
  })
})
