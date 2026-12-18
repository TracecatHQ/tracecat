import { render, screen, within } from "@testing-library/react"
import type { TableColumnRead } from "@/client"
import { ListSelectionCheckbox } from "@/components/page-toolbar"
import { TableRowSearchBar } from "@/components/tables/table-row-search-bar"

const column: TableColumnRead = {
  id: "column-1",
  name: "title",
  type: "TEXT",
}

it("puts row selection before the column filter and reuses the pagination band", () => {
  render(
    <TableRowSearchBar
      searchableColumns={[column]}
      term=""
      onTermChange={jest.fn()}
      column={column.name}
      onColumnChange={jest.fn()}
      selectAll={<ListSelectionCheckbox aria-label="Select all visible rows" />}
      pagination={<button type="button">Next page</button>}
    />
  )

  const searchBand = screen.getByRole("banner")
  expect(
    within(searchBand).getByRole("textbox", { name: "Search rows" })
  ).toBeInTheDocument()
  expect(within(searchBand).queryByRole("checkbox")).not.toBeInTheDocument()
  const filterBand = searchBand.nextElementSibling
  const selectAll = screen.getByRole("checkbox", {
    name: "Select all visible rows",
  })
  const columnFilter = screen.getByRole("combobox", {
    name: "Column to search",
  })
  const pagination = screen.getByRole("button", { name: "Next page" })
  expect(filterBand).toContainElement(selectAll)
  expect(filterBand).toContainElement(columnFilter)
  expect(filterBand).toContainElement(pagination)
  expect(selectAll.compareDocumentPosition(columnFilter)).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING
  )
})
