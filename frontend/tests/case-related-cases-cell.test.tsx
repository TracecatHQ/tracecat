import { render, screen } from "@testing-library/react"
import type { CustomCellRendererProps } from "ag-grid-react"
import type { ComponentType } from "react"
import type { TableRowRead } from "@/client"
import { buildRelatedCasesColumnDef } from "@/components/cases/case-related-cases-cell"
import { RELATED_CASE_COUNT_FIELD } from "@/lib/cases/case-rows"

jest.mock("@/hooks/use-linked-cases", () => ({
  useLinkedCases: () => ({
    linkedCases: [],
    linkedCasesIsLoading: false,
    linkedCasesError: null,
  }),
}))

const columnDef = buildRelatedCasesColumnDef({
  caseId: "case-1",
  workspaceId: "workspace-1",
  tableId: "table-1",
})
const Cell = columnDef.cellRenderer as ComponentType<
  Partial<CustomCellRendererProps<TableRowRead>> & Record<string, unknown>
>

function renderCount(count: number) {
  const row = {
    id: "row-1",
    [RELATED_CASE_COUNT_FIELD]: count,
  } as unknown as TableRowRead
  return render(<Cell data={row} {...columnDef.cellRendererParams} />)
}

describe("related cases cell", () => {
  it("shows counts up to 99 as-is", () => {
    renderCount(99)
    expect(screen.getByLabelText("99 related cases")).toHaveTextContent("99")
  })

  it("caps counts past 99 at >99", () => {
    renderCount(140)
    expect(screen.getByLabelText("140 related cases")).toHaveTextContent(">99")
  })

  it("shows a muted zero when no other case links the row", () => {
    renderCount(0)
    expect(screen.getByText("0")).toBeInTheDocument()
  })

  it("has no header text", () => {
    expect(columnDef.headerName).toBe("")
  })
})
