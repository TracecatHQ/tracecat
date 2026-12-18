import { fireEvent, render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"

function renderRows() {
  const selectRow = jest.fn()
  const editRow = jest.fn()
  render(
    <table>
      <tbody>
        <RowMenuTarget>
          <tr onClick={selectRow}>
            <td>Editable row</td>
            <td>
              <RowMenu>
                <RowMenuButton />
                <RowMenuContent>
                  <RowMenuItem onSelect={editRow}>Edit</RowMenuItem>
                  <RowMenuItem disabled>Delete</RowMenuItem>
                </RowMenuContent>
              </RowMenu>
            </td>
          </tr>
        </RowMenuTarget>
        <RowMenuTarget>
          <tr>
            <td>Read-only row</td>
          </tr>
        </RowMenuTarget>
      </tbody>
    </table>
  )
  return { selectRow, editRow }
}

test("the overflow button and right-click show the same row actions", async () => {
  const user = userEvent.setup()
  const { selectRow, editRow } = renderRows()
  const overflow = screen.getByRole("button", { name: "Open menu" })

  await user.tab()
  expect(overflow).toHaveFocus()
  await user.keyboard("{Enter}")
  let menu = await screen.findByRole("menu")
  expect(
    within(menu).getByRole("menuitem", { name: "Delete" })
  ).toHaveAttribute("aria-disabled", "true")
  await user.click(within(menu).getByRole("menuitem", { name: "Edit" }))

  fireEvent.contextMenu(screen.getByText("Editable row"))
  menu = await screen.findByRole("menu")
  expect(
    within(menu).getByRole("menuitem", { name: "Delete" })
  ).toHaveAttribute("aria-disabled", "true")
  await user.click(within(menu).getByRole("menuitem", { name: "Edit" }))

  expect(editRow).toHaveBeenCalledTimes(2)
  expect(selectRow).not.toHaveBeenCalled()
})

test("rows without actions leave the native context menu available", () => {
  renderRows()
  expect(fireEvent.contextMenu(screen.getByText("Read-only row"))).toBe(true)
  expect(screen.queryByRole("menu")).not.toBeInTheDocument()
})
