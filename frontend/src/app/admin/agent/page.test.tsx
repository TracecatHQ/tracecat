import { render, screen } from "@testing-library/react"
import AdminAgentPage from "./page"

jest.mock("@/hooks/use-admin", () => ({
  useAdminPlatformCatalog: () => ({
    catalog: {
      models: [
        {
          id: "synthetic-model",
          model_name: "Synthetic model",
          model_provider: "anthropic",
        },
      ],
    },
    isLoading: false,
    error: null,
  }),
}))

it("aligns provider rows with the shared list gutter", () => {
  render(<AdminAgentPage />)

  const provider = screen.getByRole("button", { name: /Anthropic/ })
  expect(provider.parentElement?.parentElement).toHaveClass("px-4")
})
