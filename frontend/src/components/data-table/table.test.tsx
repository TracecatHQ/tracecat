import type { ColumnDef } from "@tanstack/react-table"
import { render, screen } from "@testing-library/react"
import { DataTable } from "@/components/data-table/table"

type Item = {
  name: string
  updated: string
}

type SelectableItem = Item & {
  select: string
}

const columns: ColumnDef<Item>[] = [
  { accessorKey: "name", header: "Name" },
  { accessorKey: "updated", header: "Updated" },
]

it("aligns first and last headers and cells to the shared table gutters", () => {
  render(
    <DataTable
      columns={columns}
      data={[{ name: "Synthetic item", updated: "Just now" }]}
    />
  )

  expect(screen.getByText("Name").closest("th")).toHaveClass("first:pl-[18px]")
  expect(screen.getByText("Synthetic item").closest("td")).toHaveClass(
    "first:pl-[18px]"
  )
  expect(screen.getByText("Updated").closest("th")).toHaveClass("last:pr-0")
  expect(screen.getByText("Just now").closest("td")).toHaveClass("last:pr-0")
  expect(screen.getByRole("table").parentElement?.parentElement).toHaveClass(
    "pr-4"
  )
})

it("aligns the first data column after selection with the shared content gutter", () => {
  const selectableColumns: ColumnDef<SelectableItem>[] = [
    { accessorKey: "select", header: "Select" },
    { accessorKey: "name", header: "Name" },
  ]

  render(
    <DataTable
      columns={selectableColumns}
      data={[{ select: "", name: "First content", updated: "Just now" }]}
    />
  )

  expect(screen.getByText("Name").closest("th")).toHaveClass("pl-[18px]")
  expect(screen.getByText("First content").closest("td")).toHaveClass(
    "pl-[18px]"
  )
})

it("keeps search and select-all in separate aligned bands", () => {
  const selectableColumns: ColumnDef<SelectableItem>[] = [
    { accessorKey: "select", header: "Select" },
    { accessorKey: "name", header: "Name" },
  ]

  render(
    <DataTable
      columns={selectableColumns}
      data={[{ select: "", name: "First content", updated: "Just now" }]}
      toolbarProps={{
        filterProps: { placeholder: "Search items", column: "name" },
        selectAllLabel: "Select all items",
        paginate: false,
      }}
    />
  )

  const search = screen.getByPlaceholderText("Search items")
  const selectAll = screen.getByRole("checkbox", {
    name: "Select all items",
  })

  expect(search.closest("[data-page-toolbar]")).not.toBeNull()
  expect(selectAll.closest("[data-page-toolbar]")).toBeNull()
  expect(selectAll.closest("[data-page-filter-bar]")).not.toBeNull()
})
