/**
 * @jest-environment jsdom
 */

import { getCoreRowModel, useReactTable } from "@tanstack/react-table"
import { render, screen } from "@testing-library/react"
import { DataTablePageControls } from "@/components/data-table/pagination"

function Count({
  data,
  labeled = true,
  selected = false,
}: {
  data: string[]
  labeled?: boolean
  selected?: boolean
}) {
  const table = useReactTable({
    data,
    columns: [],
    getCoreRowModel: getCoreRowModel(),
    state: { rowSelection: selected ? { "0": true } : {} },
  })
  return (
    <DataTablePageControls
      table={table}
      itemLabel={
        labeled ? { singular: "policy", plural: "policies" } : undefined
      }
      showSelectedRows={selected}
      paginate={false}
    />
  )
}

it.each([
  { data: [], expected: "0 policies" },
  { data: ["first"], expected: "1 policy" },
  { data: ["first", "second"], expected: "2 policies" },
])("counts items as $expected", ({ data, expected }) => {
  render(<Count data={data} />)
  expect(screen.getByText(expected)).toBeInTheDocument()
})

it("preserves the generic fallback without a resource noun", () => {
  render(<Count data={["first", "second"]} labeled={false} />)
  expect(screen.getByText("2 rows")).toBeInTheDocument()
})

it("uses the total's noun for selected counts", () => {
  const { rerender } = render(<Count data={["first"]} selected />)
  expect(screen.getByText("1 of 1 policy selected")).toBeInTheDocument()
  rerender(<Count data={["first", "second"]} selected />)
  expect(screen.getByText("1 of 2 policies selected")).toBeInTheDocument()
})
