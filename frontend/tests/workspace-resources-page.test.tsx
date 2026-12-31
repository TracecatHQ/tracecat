import { render, screen } from "@testing-library/react"
import WorkspaceResourcesPage from "@/app/workspaces/[workspaceId]/library/page"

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

  it("renders built-in resources", () => {
    render(<WorkspaceResourcesPage />)

    expect(screen.getByTestId("builtin-resources-page")).toBeInTheDocument()
    expect(mockNotFound).not.toHaveBeenCalled()
  })
})
