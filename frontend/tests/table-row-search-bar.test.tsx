import { render, screen, within } from "@testing-library/react"
import type { TableColumnRead } from "@/client"
import { ListSelectionCheckbox } from "@/components/page-toolbar"
import { TableRowSearchBar } from "@/components/tables/table-row-search-bar"

const column: TableColumnRead = {
  id: "column-1",
  name: "title",
  type: "TEXT",
}

it("keeps search, pagination, and the column filter in the top band", () => {
  render(
    <TableRowSearchBar
      searchableColumns={[column]}
      term=""
      onTermChange={jest.fn()}
      column={column.name}
      onColumnChange={jest.fn()}
      rowCount={5}
      selectAll={<ListSelectionCheckbox aria-label="Select all visible rows" />}
      pagination={<button type="button">Next page</button>}
    />
  )

  const searchBand = screen.getByRole("banner")
  expect(
    within(searchBand).getByRole("textbox", { name: "Search rows" })
  ).toBeInTheDocument()
  expect(within(searchBand).getByText("5 rows")).toBeInTheDocument()
  expect(
    within(searchBand).getByRole("button", { name: "Next page" })
  ).toBeInTheDocument()
  const columnFilter = within(searchBand).getByRole("combobox", {
    name: "Column",
  })
  const nextPage = within(searchBand).getByRole("button", { name: "Next page" })
  expect(nextPage.compareDocumentPosition(columnFilter)).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING
  )
  expect(within(searchBand).queryByRole("checkbox")).not.toBeInTheDocument()
  const filterBand = searchBand.nextElementSibling
  const selectAll = screen.getByRole("checkbox", {
    name: "Select all visible rows",
  })
  expect(filterBand).toContainElement(selectAll)
  expect(selectAll.compareDocumentPosition(columnFilter)).toBe(
    Node.DOCUMENT_POSITION_PRECEDING
  )
})

it("omits the selection band when there are no rows to select", () => {
  render(
    <TableRowSearchBar
      searchableColumns={[column]}
      term=""
      onTermChange={jest.fn()}
      column={column.name}
      onColumnChange={jest.fn()}
      pagination={<button type="button">Next page</button>}
    />
  )

  const searchBand = screen.getByRole("banner")
  expect(searchBand.nextElementSibling).toBeNull()
})
