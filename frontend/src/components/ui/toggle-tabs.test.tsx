import { fireEvent, render, screen } from "@testing-library/react"
import { ToggleTabs } from "@/components/ui/toggle-tabs"

describe("ToggleTabs", () => {
  it("keeps disabled options focusable but ignores clicks", () => {
    const onValueChange = jest.fn()
    render(
      <ToggleTabs
        options={[
          { value: "form", content: "Form", disabled: true },
          { value: "yaml", content: "YAML" },
        ]}
        value="yaml"
        onValueChange={onValueChange}
      />
    )

    const formTab = screen.getByRole("button", { name: "Form" })
    expect(formTab).toHaveAttribute("aria-disabled", "true")
    expect(formTab).not.toBeDisabled()

    fireEvent.click(formTab)

    expect(onValueChange).not.toHaveBeenCalled()
  })
})
