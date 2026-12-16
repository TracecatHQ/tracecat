import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import { SettingsShell } from "@/components/sidebar/settings-shell"

let workspaces: { id: string }[] | undefined = []
let workspacesLoading = false
let lastViewed: string | undefined
let landingWorkspaceId: string | null | undefined
const useLandingWorkspace = jest.fn()

jest.mock("@/lib/hooks", () => ({
  useWorkspaceManager: () => ({
    workspaces,
    workspacesLoading,
    getLastWorkspaceId: () => lastViewed,
  }),
}))
jest.mock("@/hooks/use-landing-workspace", () => ({
  useLandingWorkspace: (args: unknown) => {
    useLandingWorkspace(args)
    return landingWorkspaceId
  },
}))
jest.mock("@/providers/scopes", () => ({
  ScopeProvider: ({ children }: { children: ReactNode }) => children,
}))
jest.mock("@/components/ui/sidebar", () => ({
  SidebarProvider: ({ children }: { children: ReactNode }) => children,
  SidebarInset: ({ children }: { children: ReactNode }) => children,
}))
jest.mock("@/components/sidebar/app-sidebar-width", () => ({
  useAppSidebarStyle: () => ({}),
}))
jest.mock("@/components/sidebar/app-sidebar", () => ({
  APP_SIDEBAR_RAIL_ONLY_CLASS: "",
  AppSidebar: () => {
    const workspaceId = jest
      .requireActual<typeof import("@/providers/workspace-id")>(
        "@/providers/workspace-id"
      )
      .useWorkspaceId()
    return <div>App sidebar for {workspaceId}</div>
  },
}))

function renderShell() {
  return render(
    <SettingsShell fallbackSidebar={<div>Standalone sidebar</div>}>
      Settings page
    </SettingsShell>
  )
}

beforeEach(() => {
  workspaces = [{ id: "workspace-1" }, { id: "workspace-2" }]
  workspacesLoading = false
  lastViewed = "workspace-2"
  landingWorkspaceId = "workspace-2"
  useLandingWorkspace.mockClear()
})

jest.mock("@/components/sidebar/settings-header", () => ({
  SettingsHeader: () => null,
}))

describe("SettingsShell", () => {
  it("shows the app sidebar of the last-viewed workspace", () => {
    renderShell()

    expect(screen.getByText("App sidebar for workspace-2")).toBeInTheDocument()
    expect(screen.getByText("Settings page")).toBeInTheDocument()
    expect(screen.queryByText("Standalone sidebar")).toBeNull()
  })

  it("ignores a last-viewed workspace the user no longer belongs to", () => {
    lastViewed = "workspace-gone"
    landingWorkspaceId = "workspace-1"

    renderShell()

    expect(useLandingWorkspace).toHaveBeenCalledWith(
      expect.objectContaining({ lastViewedWorkspaceId: undefined })
    )
    expect(screen.getByText("App sidebar for workspace-1")).toBeInTheDocument()
  })

  it("falls back to the standalone sidebar without a workspace", () => {
    workspaces = []
    landingWorkspaceId = undefined

    renderShell()

    expect(screen.getByText("Standalone sidebar")).toBeInTheDocument()
    expect(screen.getByText("Settings page")).toBeInTheDocument()
  })

  it("waits for the workspace list before choosing a sidebar", () => {
    workspaces = undefined
    workspacesLoading = true

    renderShell()

    expect(screen.queryByText("Settings page")).toBeNull()
    expect(screen.queryByText("Standalone sidebar")).toBeNull()
  })
})
