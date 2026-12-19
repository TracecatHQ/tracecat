/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import { AppSidebar } from "@/components/sidebar/app-sidebar"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"

const mockUseScopeCheck = jest.fn<
  boolean | undefined,
  [string | undefined, string[] | undefined]
>()
let mockPathname = "/workspaces/workspace-1/workflows"
let mockScopes: Record<string, boolean | undefined> = {}
let mockEntitlements: Record<string, boolean> = {}
let mockEntitlementsIsLoading = false
let mockHasEntitlementData = true
let mockAppInfo: { ee_multi_tenant: boolean } | undefined = {
  ee_multi_tenant: false,
}
let mockAppInfoIsLoading = false
let mockSearchParams = new URLSearchParams()
type MockCaseView = { id: string; name: string }
let mockCaseViews: { builtins: MockCaseView[]; pinned: MockCaseView[] } = {
  builtins: [],
  pinned: [],
}

let mockBuiltinFlagOn = true
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) =>
      mockBuiltinFlagOn && flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("next/navigation", () => ({
  useParams: () => ({}),
  usePathname: () => mockPathname,
  useSearchParams: () => mockSearchParams,
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string | undefined, anyOf?: string[]) =>
    mockUseScopeCheck(scope, anyOf),
}))

let mockFormsAccess = "loading"
jest.mock("@/components/notifications/inbox-nav-item", () => ({
  InboxNavItem: () => null,
}))
jest.mock("@/hooks/use-forms-access", () => ({
  useFormsAccess: () => mockFormsAccess,
}))

jest.mock("@/components/locked-feature-modal", () => ({
  LockedFeatureChip: () => <span>Locked</span>,
  LockedFeatureModal: () => null,
}))

jest.mock("@/components/sidebar/app-menu", () => ({
  AppMenu: () => <div>Workspace menu</div>,
}))

jest.mock("@/config/site", () => ({
  siteConfig: { links: { docs: "https://docs.example.com" } },
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({
    user: { email: "user@example.com", firstName: "User", isSuperuser: false },
  }),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({ workspace: undefined }),
}))

jest.mock("@/components/settings/settings-modal-context", () => ({
  useSettingsModal: () => ({ setOpen: jest.fn() }),
}))

jest.mock("@/components/agents/external-channels/agents-channels-href", () => ({
  useAgentsChannelsHref: () => undefined,
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (entitlement: string) =>
      mockEntitlements[entitlement] ?? false,
    isLoading: mockEntitlementsIsLoading,
    hasEntitlementData: mockHasEntitlementData,
  }),
}))

jest.mock("@/hooks/use-saved-views", () => ({
  SAVED_VIEW_PARAM: "view",
  useSavedViews: () => ({ pinned: [] }),
}))

jest.mock("@/hooks/use-case-views", () => ({
  // Like the real hook, return nothing when disabled.
  useCaseViews: (_workspaceId: string, enabled: boolean) => ({
    ...(enabled ? mockCaseViews : { builtins: [], pinned: [] }),
    personal: [],
    shared: [],
    isLoading: false,
  }),
}))

jest.mock("@/hooks/use-sessions", () => ({
  useSessions: () => ({
    sessions: [],
    isLoading: false,
    error: null,
    hasMore: false,
    isLoadingMore: false,
    loadMore: jest.fn(),
  }),
}))

jest.mock("@/hooks/use-pending-approvals-count", () => ({
  usePendingApprovalsCount: () => ({ data: 0 }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({
    appInfo: mockAppInfo,
    appInfoIsLoading: mockAppInfoIsLoading,
  }),
}))

jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: () => ({
    contentPack: {
      connections: [
        { id: "okta", status: "not_connected" },
        { id: "jira", status: "not_connected" },
      ],
      model: { ready: false },
    },
  }),
}))

jest.mock("@/components/onboarding/setup-tracecat-dialog", () => ({
  SetupTracecatDialog: () => <div data-testid="setup-tracecat-dialog" />,
  useSetupTracecat: () => ({ open: jest.fn(), close: jest.fn() }),
}))

/** The rail and panel need the sidebar and tooltip providers. */
function renderSidebar() {
  return render(
    <TooltipProvider>
      <SidebarProvider>
        <AppSidebar />
      </SidebarProvider>
    </TooltipProvider>
  )
}

/** The panel's link, which follows the rail's link of the same name. */
function panelLink(name: string): HTMLElement {
  const links = screen.getAllByRole("link", { name })
  return links[links.length - 1]
}

describe("AppSidebar", () => {
  beforeAll(() => {
    window.matchMedia = jest.fn().mockReturnValue({
      matches: false,
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
    })
  })

  beforeEach(() => {
    mockBuiltinFlagOn = true
    mockUseScopeCheck.mockReset()
    mockSearchParams = new URLSearchParams()
    mockCaseViews = { builtins: [], pinned: [] }
    mockPathname = "/workspaces/workspace-1/workflows"
    mockScopes = {}
    mockEntitlements = {
      agent_addons: true,
      service_accounts: true,
      workspace_chat: true,
    }
    mockEntitlementsIsLoading = false
    mockHasEntitlementData = true
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false
    mockUseScopeCheck.mockImplementation((scope, anyOf) =>
      scope
        ? (mockScopes[scope] ?? false)
        : (anyOf ?? []).some((candidate) => mockScopes[candidate])
    )
    mockFormsAccess = "loading"
  })

  it.each([
    ["loading", { "form:read": true, "form:update": true }, false],
    ["enabled", { "form:read": true, "form:update": true }, true],
    ["locked", { "form:read": true, "form:submission:read": true }, true],
    ["enabled", { "form:read": true, "form:submit": true }, false],
    // The list itself needs `form:read`.
    ["enabled", { "form:update": true, "form:submission:read": true }, false],
  ])(
    "links to Forms when access is %s with %j: %p",
    (access, scopes, shown) => {
      mockScopes = { "workflow:read": true, ...scopes }
      mockFormsAccess = access

      renderSidebar()

      const titles = screen.getAllByRole("link").map((link) => link.textContent)
      // Right after Workflows.
      expect(titles.indexOf("Forms")).toBe(
        shown ? titles.indexOf("Workflows") + 1 : -1
      )
    }
  )

  it("hides Chat when the user can execute agents but cannot read them", () => {
    mockScopes = {
      "agent:execute": true,
      "agent:read": false,
      "workflow:read": true,
    }

    renderSidebar()

    expect(screen.queryByLabelText("Chat")).not.toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Automate" })).toBeInTheDocument()
  })

  it("shows Chat when the user can execute and read agents", () => {
    mockScopes = {
      "agent:execute": true,
      "agent:read": true,
    }

    renderSidebar()

    expect(screen.getByRole("link", { name: "Chat" })).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "New chat" })).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Filter chats" })
    ).toBeInTheDocument()
  })

  it("does not show entitlement locks while entitlements are loading", () => {
    mockScopes = {
      "agent:execute": true,
      "agent:read": true,
    }
    mockEntitlements = {}
    mockEntitlementsIsLoading = true
    mockHasEntitlementData = false

    renderSidebar()

    expect(screen.queryByRole("link", { name: "Chat" })).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Chat" })).toBeDisabled()
  })

  it("shows entitlement locks after entitlement data confirms a feature is unavailable", () => {
    mockScopes = {
      "agent:execute": true,
      "agent:read": true,
    }
    mockEntitlements = {
      agent_addons: true,
      service_accounts: true,
      workspace_chat: false,
    }

    renderSidebar()

    // A locked section opens the upgrade dialog instead of navigating.
    expect(screen.queryByRole("link", { name: "Chat" })).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Chat" })).toBeEnabled()
  })

  it("keeps Git sync visible with a lock when the plan lacks it", () => {
    mockScopes = { "workspace_sync:update": true }

    renderSidebar()

    expect(screen.getByRole("link", { name: "Git sync" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/git-sync"
    )
    expect(screen.getByText("Requires upgrade")).toBeInTheDocument()
  })

  it("shows Git sync without a lock when the plan includes it", () => {
    mockScopes = { "workspace_sync:push": true }
    mockEntitlements = { git_sync: true }

    renderSidebar()

    expect(screen.getByRole("link", { name: "Git sync" })).toBeInTheDocument()
    expect(screen.queryByText("Requires upgrade")).not.toBeInTheDocument()
  })

  it("hides Git sync without sync or connection access", () => {
    mockScopes = { "workspace:read": true }

    renderSidebar()

    expect(
      screen.queryByRole("link", { name: "Git sync" })
    ).not.toBeInTheDocument()
    expect(screen.queryByText("Requires upgrade")).not.toBeInTheDocument()
  })

  it("lists Response under Monitor alongside Runs and Sessions", () => {
    mockPathname = "/workspaces/workspace-1/response-runs"
    mockScopes = {
      "agent:read": true,
      "case:read": true,
      "workflow:read": true,
    }

    renderSidebar()

    const link = screen.getByRole("link", { name: "Response" })
    expect(link).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/response-runs"
    )
    expect(link.closest("[data-active]")).toHaveAttribute("data-active", "true")
    expect(screen.getByRole("link", { name: "Runs" })).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Sessions" })).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: "Response actions" })
    ).not.toBeInTheDocument()
  })

  it("places Response under Automate without showing it under Cases", () => {
    mockPathname = "/workspaces/workspace-1/response-actions"
    mockScopes = {
      "case:read": true,
      "workflow:read": true,
    }

    renderSidebar()

    expect(screen.getByRole("link", { name: "Automate" })).toHaveAttribute(
      "aria-current",
      "page"
    )
    const link = screen.getByRole("link", { name: "Response" })
    expect(link).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/response-actions"
    )
    expect(link.closest("[data-active]")).toHaveAttribute("data-active", "true")
    expect(
      screen.queryByRole("link", { name: "Response actions" })
    ).not.toBeInTheDocument()
  })

  it("hides Response under Monitor from users who cannot read workflows", () => {
    mockPathname = "/workspaces/workspace-1/sessions"
    mockScopes = { "agent:read": true }

    renderSidebar()

    expect(screen.getByRole("link", { name: "Monitor" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/sessions"
    )
    expect(
      screen.queryByRole("link", { name: "Response" })
    ).not.toBeInTheDocument()
  })

  it("lists MCP servers under Integrations, not as their own item", () => {
    mockPathname = "/workspaces/workspace-1/integrations"
    mockScopes = {
      "integration:read": true,
      "secret:read": true,
      "workspace:read": true,
    }

    renderSidebar()

    expect(
      screen
        .getByRole("link", { name: "Integrations" })
        .closest("[data-active]")
    ).toHaveAttribute("data-active", "true")
    expect(
      screen.queryByRole("link", { name: "MCP servers" })
    ).not.toBeInTheDocument()
    // MCP access lives in the settings section, which is not the open one.
    expect(screen.getByRole("link", { name: "Settings" })).not.toHaveAttribute(
      "aria-current"
    )
  })

  it("lists only pinned case views and highlights the open one", () => {
    const pinnedId = "00000000-0000-4000-8000-000000000001"
    mockPathname = "/workspaces/workspace-1/cases"
    mockSearchParams = new URLSearchParams({ view: pinnedId })
    mockScopes = { "case:read": true }
    mockEntitlements = { case_addons: true }
    mockCaseViews = {
      builtins: [{ id: "assigned_to_me", name: "Assigned to me" }],
      // The hook's pinned list holds pinned built-ins too.
      pinned: [
        { id: "assigned_to_me", name: "Assigned to me" },
        { id: pinnedId, name: "Open phishing" },
      ],
    }

    renderSidebar()

    const builtin = screen.getByRole("link", { name: "Assigned to me" })
    const pinned = screen.getByRole("link", { name: "Open phishing" })
    expect(builtin).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/cases?view=assigned_to_me"
    )
    expect(pinned).toHaveAttribute(
      "href",
      `/workspaces/workspace-1/cases?view=${pinnedId}`
    )
    expect(pinned.closest("[data-active]")).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(panelLink("Cases")).toHaveAttribute("data-active", "false")
  })

  it("keeps Cases highlighted for a view that is not listed", () => {
    mockPathname = "/workspaces/workspace-1/cases"
    mockSearchParams = new URLSearchParams({ view: "deleted-view" })
    mockScopes = { "case:read": true }
    mockEntitlements = { case_addons: true }
    mockCaseViews = {
      builtins: [{ id: "assigned_to_me", name: "Assigned to me" }],
      pinned: [],
    }

    renderSidebar()

    expect(panelLink("Cases")).toHaveAttribute("data-active", "true")
  })

  it("leaves unpinned built-in views out of the sidebar", () => {
    mockPathname = "/workspaces/workspace-1/cases"
    mockScopes = { "case:read": true }
    mockEntitlements = { case_addons: true }
    mockCaseViews = {
      builtins: [{ id: "assigned_to_me", name: "Assigned to me" }],
      pinned: [],
    }

    renderSidebar()

    expect(
      screen.queryByRole("link", { name: "Assigned to me" })
    ).not.toBeInTheDocument()
  })

  it("hides pinned case views without the case add-ons entitlement", () => {
    mockPathname = "/workspaces/workspace-1/cases"
    mockScopes = { "case:read": true }
    mockEntitlements = {}
    mockCaseViews = {
      builtins: [],
      pinned: [
        { id: "00000000-0000-4000-8000-000000000001", name: "Open phishing" },
      ],
    }

    renderSidebar()

    expect(
      screen.queryByRole("link", { name: "Open phishing" })
    ).not.toBeInTheDocument()
  })

  it("shows Getting started and Library on OSS deployments for users with write scopes", () => {
    mockPathname = "/workspaces/workspace-1/agents"
    mockScopes = { "agent:read": true, "secret:create": true }
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false

    renderSidebar()

    expect(
      screen.getByRole("button", { name: /Getting started/ })
    ).toBeInTheDocument()
    expect(screen.getByRole("link", { name: /Library/i })).toBeInTheDocument()
    expect(
      screen.queryByTestId("setup-tracecat-dialog")
    ).not.toBeInTheDocument()
  })

  it("hides the Getting started button for read-only viewers while keeping Resources visible", () => {
    mockPathname = "/workspaces/workspace-1/agents"
    mockScopes = { "agent:read": true }
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false

    renderSidebar()

    expect(
      screen.queryByRole("button", { name: /Getting started/ })
    ).not.toBeInTheDocument()
    expect(screen.getByRole("link", { name: /Library/i })).toBeInTheDocument()
  })

  it("hides Getting started and Library on multi-tenant deployments", () => {
    mockScopes = { "agent:read": true, "secret:create": true }
    mockAppInfo = { ee_multi_tenant: true }
    mockAppInfoIsLoading = false

    renderSidebar()

    expect(
      screen.queryByRole("button", { name: /Getting started/ })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /Library/i })
    ).not.toBeInTheDocument()
  })

  it("hides Getting started and Library on OSS with the builtin-content-pack flag off", () => {
    mockScopes = { "agent:read": true, "secret:create": true }
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false
    mockBuiltinFlagOn = false

    renderSidebar()

    expect(
      screen.queryByRole("button", { name: /Getting started/ })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /Library/i })
    ).not.toBeInTheDocument()
  })

  it("does not mount setup entries while app info is still loading", () => {
    mockScopes = { "agent:read": true, "secret:create": true }
    mockAppInfo = undefined
    mockAppInfoIsLoading = true

    renderSidebar()

    expect(
      screen.queryByRole("button", { name: /Getting started/ })
    ).not.toBeInTheDocument()
  })
})
