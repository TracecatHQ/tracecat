/**
 * @jest-environment jsdom
 */

import { render, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { SettingsModal } from "@/components/settings/settings-modal"
import type { SettingsSection } from "@/components/settings/settings-modal-context"

const mockSetOpen = jest.fn()
const mockSetActiveSection = jest.fn()
const mockLogout = jest.fn()
const mockUseUserScopes = jest.fn()
const mockUseWorkspaceManager = jest.fn()
const mockClearLastWorkspaceId = jest.fn()
const mockWorkspaceSettingsContainer = jest.fn()

let mockScopes = ["*"]
let mockContextWorkspaceId: string | undefined = "workspace-123"
let mockLastWorkspaceId: string | undefined
let mockOpen = true
let mockActiveSection: SettingsSection = "profile"
let mockWorkspaces = [{ id: "workspace-123", name: "Workspace 123" }]
let mockScopesByWorkspaceId: Record<string, string[]> = {}
let mockChannelsPreview = false

jest.mock("@/components/settings/settings-modal-context", () => ({
  useSettingsModal: () => ({
    open: mockOpen,
    setOpen: mockSetOpen,
    activeSection: mockActiveSection,
    setActiveSection: mockSetActiveSection,
  }),
}))

jest.mock("@/components/settings/profile-settings", () => ({
  ProfileSettings: () => <div>Profile content</div>,
}))

jest.mock("@/components/settings/workspace-settings-container", () => ({
  WorkspaceSettingsContainer: ({
    workspaceId,
    activeSection,
  }: {
    workspaceId: string
    activeSection: SettingsSection
  }) => {
    mockWorkspaceSettingsContainer({ workspaceId, activeSection })
    return <div>Workspace settings content</div>
  },
}))

jest.mock("@/components/ui/dialog", () => ({
  Dialog: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? <div>{children}</div> : null,
  DialogBody: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  DialogContent: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <div className={className}>{children}</div>,
  DialogDescription: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <p className={className}>{children}</p>,
  DialogTitle: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <h2 className={className}>{children}</h2>,
}))

jest.mock("@/components/ui/separator", () => ({
  Separator: () => <hr />,
}))

jest.mock("@/components/ui/tooltip", () => ({
  TooltipProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}))

jest.mock("@/components/settings/linked-accounts-settings", () => ({
  LinkedAccountsSettings: () => <div>Linked accounts content</div>,
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (entitlement: string) =>
      entitlement === "agent_channels_preview" && mockChannelsPreview,
  }),
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuthActions: () => ({
    logout: mockLogout,
  }),
}))

jest.mock("@/lib/hooks", () => ({
  useUserScopes: (workspaceId?: string, options?: { enabled?: boolean }) => {
    mockUseUserScopes(workspaceId, options)
    return {
      userScopes: {
        scopes:
          (workspaceId && mockScopesByWorkspaceId[workspaceId]) ?? mockScopes,
      },
      isLoading: false,
    }
  },
  useWorkspaceManager: () => {
    mockUseWorkspaceManager()
    return {
      clearLastWorkspaceId: mockClearLastWorkspaceId,
      getLastWorkspaceId: () => mockLastWorkspaceId,
      workspaces: mockWorkspaces,
    }
  },
}))

jest.mock("@/providers/workspace-id", () => ({
  useOptionalWorkspaceId: () => mockContextWorkspaceId,
}))

describe("SettingsModal workspace navigation", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockScopes = ["*"]
    mockContextWorkspaceId = "workspace-123"
    mockLastWorkspaceId = undefined
    mockOpen = true
    mockActiveSection = "profile"
    mockChannelsPreview = false
    mockWorkspaces = [{ id: "workspace-123", name: "Workspace 123" }]
    mockScopesByWorkspaceId = {}
  })

  it("shows workspace settings sections for the current writable workspace", () => {
    render(<SettingsModal />)

    expect(mockUseUserScopes).toHaveBeenCalledWith("workspace-123", {
      enabled: true,
    })
    expect(
      screen.getByRole("button", { name: "AI models" })
    ).toBeInTheDocument()
    // General, Workflows, Cases and Files live on the workspace General page.
    for (const name of ["General", "Workflows", "Cases", "Files"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument()
    }
    // Git sync lives on its own workspace page, not in settings.
    expect(
      screen.queryByRole("button", { name: /git sync/i })
    ).not.toBeInTheDocument()
  })

  it("hides workspace settings sections without workspace update access", () => {
    mockScopes = ["workspace:read"]

    render(<SettingsModal />)

    expect(mockUseUserScopes).toHaveBeenCalledWith("workspace-123", {
      enabled: true,
    })
    expect(
      screen.queryByRole("button", { name: "General" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Workflows" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Files" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /git sync/i })
    ).not.toBeInTheDocument()
    expect(screen.getByText("Profile content")).toBeInTheDocument()
  })

  it("falls back to profile-only navigation outside a workspace context", () => {
    mockContextWorkspaceId = undefined
    mockWorkspaces = []

    render(<SettingsModal />)

    expect(mockUseUserScopes).toHaveBeenCalledWith(undefined, {
      enabled: false,
    })
    expect(
      screen.queryByRole("button", { name: "General" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Workflows" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Files" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /git sync/i })
    ).not.toBeInTheDocument()
    expect(screen.getByText("Profile content")).toBeInTheDocument()
  })

  it("falls back to the first accessible workspace when the last viewed cookie is stale", async () => {
    mockContextWorkspaceId = undefined
    mockLastWorkspaceId = "missing-workspace"
    mockWorkspaces = [
      { id: "workspace-456", name: "Workspace 456" },
      { id: "workspace-789", name: "Workspace 789" },
    ]

    render(<SettingsModal />)

    await waitFor(() => {
      expect(mockUseUserScopes).toHaveBeenCalledWith("workspace-456", {
        enabled: true,
      })
      expect(mockClearLastWorkspaceId).toHaveBeenCalled()
      expect(
        screen.getByRole("button", { name: "AI models" })
      ).toBeInTheDocument()
    })
  })

  it("probes additional workspaces until it finds one with update access", async () => {
    mockContextWorkspaceId = undefined
    mockLastWorkspaceId = "workspace-viewer"
    mockWorkspaces = [
      { id: "workspace-admin", name: "Zulu workspace" },
      { id: "workspace-viewer", name: "Alpha workspace" },
    ]
    mockScopesByWorkspaceId = {
      "workspace-admin": ["workspace:update"],
      "workspace-viewer": ["workspace:read"],
    }

    render(<SettingsModal />)

    await waitFor(() => {
      expect(mockUseUserScopes).toHaveBeenCalledWith("workspace-viewer", {
        enabled: true,
      })
      expect(mockUseUserScopes).toHaveBeenCalledWith("workspace-admin", {
        enabled: true,
      })
      expect(
        screen.getByRole("button", { name: "AI models" })
      ).toBeInTheDocument()
    })
  })

  it("renders workspace settings content for an active workspace section", () => {
    mockActiveSection = "workspace-models"

    render(<SettingsModal />)

    expect(mockWorkspaceSettingsContainer).toHaveBeenCalledWith({
      workspaceId: "workspace-123",
      activeSection: "workspace-models",
    })
    expect(screen.getByText("Workspace settings content")).toBeInTheDocument()
    expect(screen.queryByText("Profile content")).not.toBeInTheDocument()
  })

  it("shows linked accounts only with the channels preview", () => {
    mockActiveSection = "linked-accounts"
    mockChannelsPreview = true
    render(<SettingsModal />)
    expect(
      screen.getByRole("button", { name: "Linked accounts" })
    ).toBeInTheDocument()
    expect(screen.getByText("Linked accounts content")).toBeInTheDocument()
  })

  it("falls back to profile for linked accounts without the channels preview", () => {
    mockActiveSection = "linked-accounts"
    render(<SettingsModal />)
    expect(
      screen.queryByRole("button", { name: "Linked accounts" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByText("Linked accounts content")
    ).not.toBeInTheDocument()
    expect(screen.getByText("Profile content")).toBeInTheDocument()
  })

  it("does not run workspace hooks while closed", () => {
    mockOpen = false

    render(<SettingsModal />)

    expect(mockUseWorkspaceManager).not.toHaveBeenCalled()
    expect(mockUseUserScopes).not.toHaveBeenCalled()
    expect(mockWorkspaceSettingsContainer).not.toHaveBeenCalled()
  })
})
