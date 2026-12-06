import { render, screen } from "@testing-library/react"
import { AddCaseType } from "@/components/cases/add-case-type"
import { CaseTypesView } from "@/components/cases/case-types-view"

jest.mock("@/components/cases/case-type-sheet", () => ({
  CaseTypeSheet: () => null,
}))

jest.mock("@/hooks/use-case-types", () => ({
  useCaseTypeMutations: () => ({
    deleteCaseType: { isPending: false, mutateAsync: jest.fn() },
  }),
  useCaseTypes: () => ({
    caseTypes: [],
    caseTypesError: null,
    caseTypesIsLoading: false,
  }),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => false,
    isLoading: false,
  }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-id",
}))

describe("case type access", () => {
  it("renders the view and create button without case_addons", () => {
    render(
      <>
        <CaseTypesView />
        <AddCaseType />
      </>
    )

    expect(screen.getByText("No case types defined yet")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Create case type" })
    ).toBeInTheDocument()
  })
})
