import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { AutoSaveInput } from "@/components/settings/auto-save-input"

test("saves changed text on Enter and blur, but not while typing or twice", async () => {
  const user = userEvent.setup()
  const save = jest.fn().mockResolvedValue(undefined)
  render(<AutoSaveInput aria-label="Name" value="Original" onSave={save} />)
  const input = screen.getByRole("textbox", { name: "Name" })

  await user.click(input)
  await user.tab()
  expect(save).not.toHaveBeenCalled()
  await user.clear(input)
  await user.type(input, "First edit")
  expect(save).not.toHaveBeenCalled()
  await user.keyboard("{Enter}")
  await user.tab()
  expect(save).toHaveBeenCalledTimes(1)
  expect(save).toHaveBeenLastCalledWith("First edit")
  expect(input).toHaveValue("First edit")

  await user.clear(input)
  await user.type(input, "Second edit")
  await user.tab()
  expect(save).toHaveBeenCalledTimes(2)
  expect(save).toHaveBeenLastCalledWith("Second edit")
})

test("Escape discards the draft, and invalid or failed changes revert with an error", async () => {
  const user = userEvent.setup()
  const save = jest.fn().mockRejectedValue(new Error("Server error"))
  render(
    <AutoSaveInput
      aria-label="Name"
      value="Original"
      onSave={save}
      validate={(value) => (value ? undefined : "Enter a name.")}
    />
  )
  const input = screen.getByRole("textbox", { name: "Name" })

  await user.type(input, " draft{Escape}")
  await user.tab()
  expect(input).toHaveValue("Original")
  expect(save).not.toHaveBeenCalled()

  await user.clear(input)
  await user.keyboard("{Enter}")
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a name.")
  expect(input).toHaveValue("Original")
  expect(save).not.toHaveBeenCalled()

  await user.type(input, " change{Enter}")
  expect(save).toHaveBeenCalledTimes(1)
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Could not save this change."
  )
  expect(input).toHaveValue("Original")
})
