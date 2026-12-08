/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import type { CaseLinkedTableRead, CaseTableRowRead } from "@/client"
import {
  CaseRowProfileDrawer,
  type CaseRowProfileTarget,
  getRowDisplayName,
} from "@/components/cases/case-row-profile-drawer"
import { useCaseRowsPagination } from "@/hooks/pagination/use-case-rows-pagination"

jest.mock("@/hooks/pagination/use-case-rows-pagination", () => ({
  useCaseRowsPagination: jest.fn(),
}))

jest.mock("@/components/cases/case-related-cases-list", () => ({
  CaseRelatedCasesList: ({ rowId }: { rowId: string }) => (
    <div data-testid="related-cases" data-row-id={rowId} />
  ),
}))

jest.mock("@/components/cases/case-value-drawer", () => ({
  DRAWER_AUTOFOCUS_ATTRIBUTE: "data-drawer-autofocus",
  CaseValueDrawer: ({
    open,
    title,
    children,
  }: {
    open: boolean
    title: string
    children: ReactNode
  }) =>
    open ? (
      <div role="dialog" aria-label={title}>
        {children}
      </div>
    ) : null,
}))

// Radix Select needs layout APIs jsdom lacks; a native select stands in.
jest.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    children,
  }: {
    value?: string
    onValueChange: (value: string) => void
    children: ReactNode
  }) => (
    <select
      aria-label="Linked table"
      value={value}
      onChange={(event) => onValueChange(event.target.value)}
    >
      {children}
    </select>
  ),
  SelectTrigger: () => null,
  SelectValue: () => null,
  SelectContent: ({ children }: { children: ReactNode }) => <>{children}</>,
  SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
    <option value={value}>{children}</option>
  ),
}))

const mockUseCaseRowsPagination = jest.mocked(useCaseRowsPagination)

function makeRow(
  rowId: string,
  data: Record<string, unknown> | null,
  relatedCaseCount = 0
): CaseTableRowRead {
  return {
    id: `link-${rowId}`,
    case_id: "case-1",
    table_id: "table-1",
    table_name: "Assets",
    row_id: rowId,
    row_data: data,
    is_row_available: data !== null,
    related_case_count: relatedCaseCount,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  }
}

const ROWS = [
  makeRow("r1", { hostname: "gateway-01", owner: null, tags: ["edge"] }, 2),
  makeRow("r2", { hostname: "db-02", owner: "ops" }, 1),
]

const LINKED_TABLES: CaseLinkedTableRead[] = [
  {
    table_id: "table-1",
    table_name: "Assets",
    row_count: 2,
    columns: [
      { id: "c1", name: "hostname", type: "TEXT" },
      { id: "c2", name: "owner", type: "TEXT" },
      { id: "c3", name: "tags", type: "JSONB" },
    ] as CaseLinkedTableRead["columns"],
  },
  {
    table_id: "table-2",
    table_name: "Users",
    row_count: 1,
    columns: [],
  },
]

const goToNextPage = jest.fn()
const goToPreviousPage = jest.fn()
const goToFirstPage = jest.fn()

function setRows(
  rows: CaseTableRowRead[],
  isLoading = false,
  page: { currentPage?: number; hasNextPage?: boolean } = {}
) {
  const currentPage = page.currentPage ?? 0
  mockUseCaseRowsPagination.mockReturnValue({
    data: rows,
    isLoading,
    isPlaceholderData: false,
    hasNextPage: page.hasNextPage ?? false,
    hasPreviousPage: currentPage > 0,
    currentPage,
    goToNextPage,
    goToPreviousPage,
    goToFirstPage,
  } as unknown as ReturnType<typeof useCaseRowsPagination>)
}

function renderDrawer(
  target: CaseRowProfileTarget | null,
  onTargetChange = jest.fn(),
  onClose = jest.fn()
) {
  const drawer = (current = target) => (
    <CaseRowProfileDrawer
      target={current}
      onTargetChange={onTargetChange}
      onClose={onClose}
      caseId="case-1"
      workspaceId="ws-1"
      linkedTables={LINKED_TABLES}
    />
  )
  const view = render(drawer())
  return {
    onTargetChange,
    onClose,
    rerender: (next = target) => view.rerender(drawer(next)),
  }
}

beforeEach(() => {
  jest.clearAllMocks()
  setRows(ROWS)
})

describe("CaseRowProfileDrawer", () => {
  it("fetches nothing while closed", () => {
    renderDrawer(null)

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    expect(mockUseCaseRowsPagination).not.toHaveBeenCalled()
  })

  it("shows the row's name, related case count, values and cases", async () => {
    const user = userEvent.setup()
    renderDrawer({ tableId: "table-1", rowId: "r1" })

    expect(
      screen.getByRole("heading", { name: "gateway-01" })
    ).toBeInTheDocument()
    expect(screen.getByText("2 related cases")).toBeInTheDocument()
    expect(screen.getByText("hostname")).toBeInTheDocument()
    expect(screen.getByText(/"edge"/)).toBeInTheDocument()
    expect(screen.getByText("1 of 2")).toBeInTheDocument()
    expect(screen.queryByTestId("related-cases")).toBeNull()

    await user.click(screen.getByRole("tab", { name: /Related cases\s*2/ }))

    expect(screen.getByTestId("related-cases")).toHaveAttribute(
      "data-row-id",
      "r1"
    )
    expect(screen.queryByText("hostname")).toBeNull()
  })

  it("takes focus back when loading a row unmounts a focused tab", () => {
    const { rerender } = renderDrawer({ tableId: "table-1", rowId: "r1" })
    screen.getByRole("tab", { name: /Entity/ }).focus()

    setRows(ROWS, true)
    rerender()

    expect(document.activeElement).toHaveAttribute("data-drawer-autofocus")
  })

  it("keeps the chosen tab while stepping to another row", async () => {
    const user = userEvent.setup()
    const { rerender } = renderDrawer({ tableId: "table-1", rowId: "r1" })

    await user.click(screen.getByRole("tab", { name: /Related cases/ }))
    rerender({ tableId: "table-1", rowId: "r2" })

    expect(screen.getByRole("tab", { name: /Related cases/ })).toHaveAttribute(
      "data-state",
      "active"
    )
    expect(screen.getByTestId("related-cases")).toHaveAttribute(
      "data-row-id",
      "r2"
    )
  })

  it("steps through rows with the buttons and arrow keys", async () => {
    const user = userEvent.setup()
    const { onTargetChange } = renderDrawer({
      tableId: "table-1",
      rowId: "r1",
    })

    expect(screen.getByRole("button", { name: "Previous row" })).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Next row" }))
    expect(onTargetChange).toHaveBeenLastCalledWith({
      tableId: "table-1",
      rowId: "r2",
    })

    onTargetChange.mockClear()
    fireEvent.keyDown(document.body, { key: "ArrowDown" })
    expect(onTargetChange).toHaveBeenLastCalledWith({
      tableId: "table-1",
      rowId: "r2",
    })
  })

  it("leaves arrow keys typed into a field alone", () => {
    const { onTargetChange } = renderDrawer({
      tableId: "table-1",
      rowId: "r1",
    })
    const input = document.createElement("input")
    document.body.appendChild(input)

    fireEvent.keyDown(input, { key: "ArrowDown" })

    expect(onTargetChange).not.toHaveBeenCalled()
    input.remove()
  })

  it("switches table and opens its first row once loaded", async () => {
    const user = userEvent.setup()
    const { onTargetChange } = renderDrawer({
      tableId: "table-1",
      rowId: "r1",
    })

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Linked table" }),
      "table-2"
    )
    expect(onTargetChange).toHaveBeenLastCalledWith({
      tableId: "table-2",
      rowId: null,
    })
  })

  it("resolves a pending first row from the loaded rows", () => {
    const { onTargetChange } = renderDrawer({
      tableId: "table-1",
      rowId: null,
    })

    expect(onTargetChange).toHaveBeenCalledWith({
      tableId: "table-1",
      rowId: "r1",
    })
  })

  it("looks for a row past the first page on the next one", () => {
    setRows(ROWS, false, { hasNextPage: true })
    renderDrawer({ tableId: "table-1", rowId: "r250" })

    expect(goToNextPage).toHaveBeenCalled()
    expect(
      screen.queryByText("This row is no longer linked to the case.")
    ).not.toBeInTheDocument()
  })

  it("rewinds to the first page when a later page empties", () => {
    setRows([], false, { currentPage: 1 })
    renderDrawer({ tableId: "table-1", rowId: "r201" })

    expect(goToFirstPage).toHaveBeenCalledTimes(1)
  })

  it("rewinds again for a row found by an earlier rewind", () => {
    const page1 = [makeRow("r201", { hostname: "web-201" })]
    setRows(page1, false, { currentPage: 1 })
    const { rerender } = renderDrawer({ tableId: "table-1", rowId: "r1" })
    expect(goToFirstPage).toHaveBeenCalledTimes(1)

    setRows(ROWS)
    rerender()
    expect(
      screen.getByRole("heading", { name: "gateway-01" })
    ).toBeInTheDocument()

    setRows(page1, false, { currentPage: 1 })
    rerender({ tableId: "table-1", rowId: "r201" })
    rerender({ tableId: "table-1", rowId: "r1" })
    expect(goToFirstPage).toHaveBeenCalledTimes(2)
  })

  it("steps past the page's last row onto the next page", async () => {
    const user = userEvent.setup()
    const onTargetChange = jest.fn()
    setRows(ROWS, false, { hasNextPage: true })
    const { rerender } = renderDrawer(
      { tableId: "table-1", rowId: "r2" },
      onTargetChange
    )
    expect(screen.getByText("2 of 2+")).toBeInTheDocument()
    // The real hook shows the old page as a placeholder while the next loads.
    goToNextPage.mockImplementation(() =>
      setRows(ROWS, true, { hasNextPage: true })
    )

    await user.click(screen.getByRole("button", { name: "Next row" }))
    expect(goToNextPage).toHaveBeenCalledTimes(1)

    setRows([makeRow("r201", { hostname: "web-201" })], false, {
      currentPage: 1,
    })
    rerender()
    expect(onTargetChange).toHaveBeenLastCalledWith({
      tableId: "table-1",
      rowId: "r201",
    })
  })

  it("says so when the row's source row was deleted", () => {
    setRows([makeRow("r9", null)])
    renderDrawer({ tableId: "table-1", rowId: "r9" })

    expect(
      screen.getByText("The source row was deleted from the table.")
    ).toBeInTheDocument()
  })
})

describe("getRowDisplayName", () => {
  it("uses the first non-empty text or number value", () => {
    const columns = [
      { id: "a", name: "a", type: "TEXT" },
      { id: "b", name: "b", type: "INTEGER" },
    ] as CaseLinkedTableRead["columns"]

    expect(getRowDisplayName(makeRow("r1", { a: "", b: 42 }), columns)).toBe(
      "42"
    )
  })

  it("falls back to the row id", () => {
    expect(getRowDisplayName(makeRow("abcdef1234", {}), [])).toBe(
      "Row abcdef12"
    )
  })
})
