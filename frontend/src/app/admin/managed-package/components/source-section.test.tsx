import { render, screen } from "@testing-library/react"
import { useManagedSource } from "../use-managed-package"
import { SourceSection } from "./source-section"

jest.mock("../use-managed-package", () => ({
  useManagedSource: jest.fn(),
}))

test("renders source metadata in small, muted text", () => {
  const source = {
    workspace_id: "11111111-1111-4111-8111-111111111111",
    organization_id: "22222222-2222-4222-8222-222222222222",
    git_provider: "github" as const,
    git_repo_url: "https://git.example.com/demo/workspace-package",
  }
  jest.mocked(useManagedSource).mockReturnValue({
    source,
    isLoading: false,
    error: null,
    setSource: jest.fn(),
    setSourcePending: false,
  })

  render(<SourceSection />)

  for (const value of [
    source.workspace_id,
    source.organization_id,
    source.git_provider,
    source.git_repo_url,
  ]) {
    expect(screen.getByText(value)).toHaveClass(
      "text-xs",
      "text-muted-foreground"
    )
  }
})
