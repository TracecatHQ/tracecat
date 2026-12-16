import { render, screen } from "@testing-library/react"
import { AppSidebar } from "@/components/sidebar/app-sidebar"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"

let scopes: Record<string, boolean | undefined> = {}
let entitlements: string[] = []

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) => flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))
jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-1/workflows",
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
  SAVED_VIEW_PARAM: "view",
  useSavedViews: (resource: string) => ({
    pinned: resource === "sessions" ? pinnedSessionViews : [],
  }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/components/sidebar/app-menu", () => ({
  AppMenu: () => null,
}))
jest.mock("@/components/sidebar/sidebar-user-nav", () => ({
  SidebarUserNav: () => null,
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

    expect(screen.getByRole("link", { name: "Workflows" })).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: "Triggers" })
    ).not.toBeInTheDocument()
  })
})

describe("AppSidebar Sessions item", () => {
  it("links to sessions and lists pinned session views under it", () => {
    scopes["agent:read"] = true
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
