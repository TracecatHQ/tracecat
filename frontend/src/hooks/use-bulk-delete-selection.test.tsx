import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useBulkDeleteSelection } from "@/hooks/use-bulk-delete-selection"

function List({ remove }: { remove: (id: string) => Promise<void> }) {
  const { toolbar, dialog, rowCheckbox } = useBulkDeleteSelection({
    noun: "workflow",
    eligibleIds: ["first", "second"],
    remove,
  })
  return (
    <>
      {toolbar?.selectAll}
      {toolbar?.actions}
      {dialog}
      {rowCheckbox("first", "First")}
      {rowCheckbox("second", "Second")}
      {rowCheckbox("managed", "Managed")}
    </>
  )
}

test("confirms bulk deletion and keeps failed items selected", async () => {
  const user = userEvent.setup()
  const remove = jest.fn(async (id: string) => {
    if (id === "second") throw new Error("Delete failed")
  })
  render(<List remove={remove} />)
  expect(
    screen.queryByRole("checkbox", { name: "Select Managed" })
  ).not.toBeInTheDocument()
  await user.click(
    screen.getByRole("checkbox", { name: "Select all visible workflows" })
  )
  await user.click(screen.getByRole("button", { name: "Actions" }))
  await user.click(
    screen.getByRole("option", { name: "Delete selected workflows" })
  )
  const dialog = within(screen.getByRole("alertdialog"))
  expect(remove).not.toHaveBeenCalled()
  await user.type(dialog.getByRole("textbox"), "delete")
  await user.click(dialog.getByRole("button", { name: "Delete" }))
  expect(await screen.findByText("1 selected")).toBeInTheDocument()
  expect(remove.mock.calls).toEqual([["first"], ["second"]])
  expect(screen.getByRole("checkbox", { name: "Select Second" })).toBeChecked()
  expect(
    screen.getByRole("checkbox", { name: "Select First" })
  ).not.toBeChecked()
})

test("keeps the selection gutter when nothing is selectable and hides unchecked row checkboxes until hover", () => {
  function EmptyList() {
    const { toolbar, rowCheckbox } = useBulkDeleteSelection({
      noun: "agent",
      eligibleIds: [],
      remove: jest.fn(),
    })
    return (
      <>
        <div data-testid="header-slot">{toolbar.selectAll}</div>
        <div data-testid="folder-slot">{rowCheckbox(null, "Development")}</div>
      </>
    )
  }

  render(<EmptyList />)
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument()
  expect(screen.getByTestId("header-slot").firstElementChild).toHaveClass("w-7")
  expect(screen.getByTestId("folder-slot").firstElementChild).toHaveClass("w-7")
})
