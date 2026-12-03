/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import WorkspaceGitSyncPage from "@/app/workspaces/[workspaceId]/git-sync/page"
import { hasGrantedScope } from "@/lib/scopes"

let mockEntitlements = {
  hasEntitlement: (_key: string) => false,
  hasEntitlementData: true,
  isLoading: false,
}

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => mockEntitlements,
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: { id: "workspace-1", name: "Workspace 1", settings: {} },
    workspaceLoading: false,
    workspaceError: null,
  }),
}))

let mockScopes: Record<string, boolean | undefined> = {}

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockScopes[scope],
}))

jest.mock("@/components/loading/spinner", () => ({
  CenteredSpinner: () => <div>Loading</div>,
}))

jest.mock("@/components/workspace-sync/git-sync-view", () => ({
  GitSyncHeader: () => <header>Git Sync</header>,
  GitSyncView: ({
    canPush,
    canPull,
    canReadConnection,
    canUpdateConnection,
    canDeleteConnection,
  }: {
    canPush: boolean
    canPull: boolean
    canReadConnection?: boolean
    canUpdateConnection?: boolean
    canDeleteConnection?: boolean
  }) => (
    <div>
      Git Sync view push={String(canPush)} pull={String(canPull)} read=
      {String(canReadConnection)} update={String(canUpdateConnection)} delete=
      {String(canDeleteConnection)}
    </div>
  ),
}))

beforeEach(() => {
  mockScopes = {
    "workspace_sync:push": true,
    "workspace_sync:pull": true,
    "workspace_sync:read": true,
    "workspace_sync:update": true,
    "workspace_sync:delete": true,
  }
})

describe("WorkspaceGitSyncPage", () => {
  it("asks to reload when the plan can't be checked, not to upgrade", () => {
    mockEntitlements = {
      hasEntitlement: () => false,
      hasEntitlementData: false,
      isLoading: false,
    }

    render(<WorkspaceGitSyncPage />)

    expect(screen.getByText("Unable to check plan access")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument()
    expect(screen.queryByText("Upgrade required")).not.toBeInTheDocument()
  })

  it("shows the upgrade state when the plan lacks Git Sync", () => {
    mockEntitlements = {
      hasEntitlement: () => false,
      hasEntitlementData: true,
      isLoading: false,
    }

    render(<WorkspaceGitSyncPage />)

    expect(screen.getByText("Upgrade required")).toBeInTheDocument()
  })

  it("shows the page when the plan includes Git Sync", () => {
    mockEntitlements = {
      hasEntitlement: () => true,
      hasEntitlementData: true,
      isLoading: false,
    }

    render(<WorkspaceGitSyncPage />)

    expect(screen.getByText(/Git Sync view/)).toHaveTextContent(
      "push=true pull=true read=true update=true delete=true"
    )
  })

  describe("permissions", () => {
    beforeEach(() => {
      mockEntitlements = {
        hasEntitlement: () => true,
        hasEntitlementData: true,
        isLoading: false,
      }
    })

    it("waits while a permission check is unresolved", () => {
      mockScopes = {
        "workspace_sync:push": true,
        "workspace_sync:pull": undefined,
        "workspace_sync:read": true,
        "workspace_sync:update": true,
        "workspace_sync:delete": true,
      }

      render(<WorkspaceGitSyncPage />)

      expect(screen.getByText("Loading")).toBeInTheDocument()
    })

    it("refuses viewers who can neither sync nor manage the connection", () => {
      mockScopes = {
        "workspace_sync:push": false,
        "workspace_sync:pull": false,
        "workspace_sync:read": false,
        "workspace_sync:update": false,
        "workspace_sync:delete": false,
      }

      render(<WorkspaceGitSyncPage />)

      expect(
        screen.getByText("You don't have permission to sync this workspace.")
      ).toBeInTheDocument()
      expect(screen.queryByText(/Git Sync view/)).not.toBeInTheDocument()
    })

    it("lets connection admins in without sync access", () => {
      mockScopes = {
        "workspace_sync:push": false,
        "workspace_sync:pull": false,
        "workspace_sync:read": true,
        "workspace_sync:update": true,
        "workspace_sync:delete": false,
      }

      render(<WorkspaceGitSyncPage />)

      expect(screen.getByText(/Git Sync view/)).toHaveTextContent(
        "push=false pull=false read=true update=true delete=false"
      )
    })

    it("passes push-only access through for editors", () => {
      mockScopes = {
        "workspace_sync:push": true,
        "workspace_sync:pull": false,
        "workspace_sync:read": false,
        "workspace_sync:update": false,
        "workspace_sync:delete": false,
      }

      render(<WorkspaceGitSyncPage />)

      expect(screen.getByText(/Git Sync view/)).toHaveTextContent(
        "push=true pull=false read=false update=false delete=false"
      )
    })
  })

  describe("hasGrantedScope", () => {
    it("treats :update as implying :read to match backend RBAC", () => {
      expect(hasGrantedScope("org:vcs:read", ["org:vcs:update"])).toBe(true)
      expect(
        hasGrantedScope("workspace_sync:read", ["workspace_sync:update"])
      ).toBe(true)
      expect(hasGrantedScope("org:vcs:update", ["org:vcs:read"])).toBe(false)
    })
  })
})
