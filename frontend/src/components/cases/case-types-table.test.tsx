import { fireEvent, render, screen } from "@testing-library/react"
import type { CaseTypeReadMinimal } from "@/client"
import { CaseTypesTable } from "@/components/cases/case-types-table"

const CASE_TYPE: CaseTypeReadMinimal = {
  id: "3c1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a44",
  ref: "phishing",
  name: "Phishing",
  description: "Reported phishing email",
  version: 3,
  case_count: 12,
  updated_at: "2026-01-01T00:00:00Z",
}

describe("CaseTypesTable", () => {
  it("shows a row per case type and opens it for editing on click", () => {
    const onEdit = jest.fn()
    render(
      <CaseTypesTable
        caseTypes={[CASE_TYPE]}
        onEdit={onEdit}
        onDuplicate={jest.fn()}
        onDelete={jest.fn()}
      />
    )

    expect(screen.getByText("Reference")).toBeInTheDocument()
    expect(screen.getByText("phishing")).toBeInTheDocument()
    expect(screen.getByText("v3")).toBeInTheDocument()
    expect(screen.getByText("12")).toBeInTheDocument()

    fireEvent.click(screen.getByText("Phishing"))
    expect(onEdit).toHaveBeenCalledWith(CASE_TYPE)
  })
})
