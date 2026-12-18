/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { CaseFieldReadMinimal } from "@/client"
import { CustomFieldsTable } from "@/components/cases/custom-fields-table"
import { QueryClient, QueryClientProvider } from "@/lib/query"

// No resource is managed by Tracecat in these tests.
jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    managedResources: [],
    detachedCopies: [],
    isLoading: false,
    isManaged: () => false,
    getManaged: () => undefined,
    getDetachedCopy: () => undefined,
  }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const fields: CaseFieldReadMinimal[] = [
  {
    id: "analyst_verdict",
    name: "analyst_verdict",
    display_name: "Analyst verdict",
    type: "TEXT",
    description: "",
    nullable: true,
    default: null,
    reserved: false,
    options: null,
    kind: null,
    required_on_closure: false,
  },
]

describe("CustomFieldsTable", () => {
  it("shows the human name and reference as separate columns", () => {
    const queryClient = new QueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <CustomFieldsTable fields={fields} onDeleteField={jest.fn()} />
      </QueryClientProvider>
    )

    expect(screen.getByText("Field name")).toBeInTheDocument()
    expect(screen.getByText("Reference")).toBeInTheDocument()
    expect(screen.getByText("Analyst verdict")).toBeInTheDocument()
    expect(screen.getByText("analyst_verdict")).toBeInTheDocument()
    expect(
      screen
        .getAllByRole("columnheader")
        .slice(0, 3)
        .map((header) => header.textContent)
    ).toEqual(["Field name", "Data type", "Reference"])
    expect(screen.getByPlaceholderText("Search fields...")).toBeInTheDocument()
    expect(screen.getByText("1 field")).toBeInTheDocument()
    expect(screen.queryByText("Limit")).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Next page" })).toBeNull()
  })
})
