/** @jest-environment jsdom */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ContentPackRead } from "@/client"
import { WorkspaceContentPackSettings } from "@/components/settings/workspace-content-pack-settings"
import { toast } from "@/components/ui/use-toast"

const mockInstallContentPack = jest.fn()
const mockUseContentPack = jest.fn()
const mockUseScopeCheck = jest.fn()
let mockPack: ContentPackRead

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockUseScopeCheck(scope),
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: (...args: unknown[]) => mockUseContentPack(...args),
  useInstallContentPack: () => ({
    installContentPack: mockInstallContentPack,
    installPending: false,
  }),
}))

function contentPack(install: ContentPackRead["install"]): ContentPackRead {
  return {
    version: "1.2.0",
    categories: [],
    connections: [],
    skills: [],
    agents: [],
    workflows: [],
    tables: [],
    model: { ready: false },
    install,
  }
}

beforeEach(() => {
  jest.clearAllMocks()
  mockUseScopeCheck.mockReturnValue(true)
  mockPack = contentPack({
    installed: false,
    installed_version: null,
    available_version: "1.2.0",
    has_managed_target: false,
    agent_ids: {},
    skill_ids: {},
    workflow_ids: {},
    response_action_ids: {},
    table_ids: {},
  })
  mockUseContentPack.mockReturnValue({
    contentPack: mockPack,
    contentPackLoading: false,
    contentPackError: null,
  })
  mockInstallContentPack.mockResolvedValue(mockPack)
})

test("shows Install and invokes the content-pack installation", async () => {
  render(<WorkspaceContentPackSettings workspaceId="workspace-test" />)

  fireEvent.click(screen.getByRole("button", { name: "Install" }))

  await waitFor(() => {
    expect(mockInstallContentPack).toHaveBeenCalledTimes(1)
    expect(toast).toHaveBeenCalledWith({
      title: "Built-in content pack installed",
      variant: "success",
    })
  })
})

test("hides the action for a managed rollout workspace", () => {
  mockPack = contentPack({
    installed: false,
    installed_version: null,
    available_version: "1.2.0",
    has_managed_target: true,
    agent_ids: {},
    skill_ids: {},
    workflow_ids: {},
    response_action_ids: {},
    table_ids: {},
  })
  mockUseContentPack.mockReturnValue({
    contentPack: mockPack,
    contentPackLoading: false,
    contentPackError: null,
  })

  render(<WorkspaceContentPackSettings workspaceId="workspace-test" />)

  expect(screen.getByText("Managed by Tracecat rollouts")).toBeInTheDocument()
  expect(
    screen.queryByRole("button", { name: "Install" })
  ).not.toBeInTheDocument()
})

test("hides the section when any installation scope is missing", () => {
  mockUseScopeCheck.mockImplementation(
    (scope: string) => scope !== "table:update"
  )

  render(<WorkspaceContentPackSettings workspaceId="workspace-test" />)

  expect(
    screen.queryByRole("heading", { name: "Built-in content" })
  ).not.toBeInTheDocument()
  expect(mockUseContentPack).toHaveBeenCalledWith("workspace-test", {
    enabled: false,
  })
})

test("hides the section when agent read scope is missing", () => {
  mockUseScopeCheck.mockImplementation(
    (scope: string) => scope !== "agent:read"
  )

  render(<WorkspaceContentPackSettings workspaceId="workspace-test" />)

  expect(
    screen.queryByRole("heading", { name: "Built-in content" })
  ).not.toBeInTheDocument()
  expect(mockUseContentPack).toHaveBeenCalledWith("workspace-test", {
    enabled: false,
  })
})

test("shows the API error in a toast when installation fails", async () => {
  mockInstallContentPack.mockRejectedValueOnce(new Error("Name collision"))

  render(<WorkspaceContentPackSettings workspaceId="workspace-test" />)

  fireEvent.click(screen.getByRole("button", { name: "Install" }))

  await waitFor(() => {
    expect(toast).toHaveBeenCalledWith({
      title: "Could not install the built-in content pack",
      description: "Name collision",
      variant: "destructive",
    })
  })
})
