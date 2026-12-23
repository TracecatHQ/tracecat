import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { BulkActionsPalette } from "@/components/command-palette/bulk-actions-palette"

test("filters and runs a bulk action by keyboard without clearing selection", async () => {
  const user = userEvent.setup()
  const edit = jest.fn()
  const remove = jest.fn()
  const clear = jest.fn()
  render(
    <BulkActionsPalette
      count={3}
      clear={clear}
      actions={[
        { label: "Edit rows", run: edit },
        { label: "Delete rows", run: remove },
      ]}
    />
  )
  expect(screen.getByText("3 selected")).toBeInTheDocument()
  await user.click(screen.getByRole("button", { name: "Actions" }))
  await user.type(
    screen.getByRole("combobox", { name: "Search bulk actions" }),
    "edit"
  )
  expect(
    screen.queryByRole("option", { name: "Delete rows" })
  ).not.toBeInTheDocument()
  await user.keyboard("{Enter}")
  expect(edit).toHaveBeenCalledTimes(1)
  expect(remove).not.toHaveBeenCalled()
  expect(clear).not.toHaveBeenCalled()
  await user.click(screen.getByRole("button", { name: "Clear selection" }))
  expect(clear).toHaveBeenCalledTimes(1)
})
