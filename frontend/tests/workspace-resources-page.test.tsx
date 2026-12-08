import { render, screen } from "@testing-library/react"
import WorkspaceResourcesPage from "@/app/workspaces/[workspaceId]/resources/page"

const mockNotFound = jest.fn(() => {
  throw new Error("NEXT_NOT_FOUND")
})
let mockStatus = { enabled: true, isLoading: false }

jest.mock("next/navigation", () => ({
  notFound: () => mockNotFound(),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/hooks/use-builtin-content-pack-enabled", () => ({
  useBuiltinContentPackStatus: () => mockStatus,
}))

jest.mock("@/components/onboarding/builtin-resources-page", () => ({
  BuiltinResourcesPage: () => <div data-testid="builtin-resources-page" />,
}))

jest.mock("@/components/loading/spinner", () => ({
  CenteredSpinner: () => <div data-testid="spinner" />,
}))

describe("WorkspaceResourcesPage", () => {
  beforeEach(() => {
    mockNotFound.mockClear()
    mockStatus = { enabled: true, isLoading: false }
  })

  it("renders built-in resources with the builtin-content-pack flag on", () => {
    render(<WorkspaceResourcesPage />)

    expect(screen.getByTestId("builtin-resources-page")).toBeInTheDocument()
    expect(mockNotFound).not.toHaveBeenCalled()
  })

  it("waits while app info and feature flags load", () => {
    mockStatus = { enabled: false, isLoading: true }

    render(<WorkspaceResourcesPage />)

    expect(screen.getByTestId("spinner")).toBeInTheDocument()
    expect(mockNotFound).not.toHaveBeenCalled()
  })

  it("is not found with the flag off or on multi-tenant", () => {
    mockStatus = { enabled: false, isLoading: false }
    jest.spyOn(console, "error").mockImplementation(() => {})

    expect(() => render(<WorkspaceResourcesPage />)).toThrow("NEXT_NOT_FOUND")
    expect(mockNotFound).toHaveBeenCalled()
    expect(
      screen.queryByTestId("builtin-resources-page")
    ).not.toBeInTheDocument()
  })
})
