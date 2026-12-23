/**
 * @jest-environment jsdom
 */

import { act, fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseFieldReadMinimal } from "@/client"
import { CaseClosureDialog } from "@/components/cases/case-closure-dialog"

jest.mock("@/components/cases/case-description-editor", () => ({
  CaseDescriptionEditor: ({
    initialContent,
    onChange,
  }: {
    initialContent: string
    onChange: (value: string) => void
  }) => (
    <textarea
      aria-label="Rich text editor"
      defaultValue={initialContent}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}))

jest.mock("@uiw/react-codemirror", () => ({
  __esModule: true,
  default: ({
    value,
    onChange,
  }: {
    value: string
    onChange: (value: string) => void
  }) => (
    <textarea
      aria-label="JSON editor"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}))

beforeAll(() => {
  if (!HTMLElement.prototype.hasPointerCapture) {
    Object.defineProperty(HTMLElement.prototype, "hasPointerCapture", {
      value: () => false,
    })
  }
  if (!HTMLElement.prototype.setPointerCapture) {
    Object.defineProperty(HTMLElement.prototype, "setPointerCapture", {
      value: () => undefined,
    })
  }
  if (!HTMLElement.prototype.releasePointerCapture) {
    Object.defineProperty(HTMLElement.prototype, "releasePointerCapture", {
      value: () => undefined,
    })
  }
  if (!HTMLElement.prototype.scrollIntoView) {
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      value: () => undefined,
    })
  }
})

beforeEach(() => {
  jest.clearAllMocks()
})

const requiredFields: CaseFieldReadMinimal[] = [
  {
    id: "closure_reason",
    name: "closure_reason",
    display_name: "Closure reason",
    type: "TEXT",
    description: "Why the case was closed",
    nullable: true,
    default: null,
    reserved: false,
    options: null,
    kind: null,
    required_on_closure: true,
  },
]

/**
 * Radix registers its outside-pointer listener inside a `setTimeout(..., 0)`,
 * so the dismissal assertions are only meaningful once that timer has run.
 */
async function flushOutsideListeners() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

function renderClosureDialog(onOpenChange: jest.Mock) {
  return render(
    <CaseClosureDialog
      open={true}
      onOpenChange={onOpenChange}
      targetStatus="closed"
      requiredFields={requiredFields}
      requiredDropdowns={[]}
      currentFieldValues={{ closure_reason: "False positive" }}
      onSubmit={jest.fn()}
    />
  )
}

describe("CaseClosureDialog", () => {
  it("has no cancel button", () => {
    renderClosureDialog(jest.fn())

    expect(
      screen.queryByRole("button", { name: /cancel/i })
    ).not.toBeInTheDocument()
  })

  it("does not close on a backdrop click", async () => {
    const onOpenChange = jest.fn()
    renderClosureDialog(onOpenChange)
    await flushOutsideListeners()

    fireEvent.pointerDown(document.body)
    fireEvent.click(document.body)

    expect(onOpenChange).not.toHaveBeenCalled()
  })

  it("closes on Escape", async () => {
    const user = userEvent.setup()
    const onOpenChange = jest.fn()
    renderClosureDialog(onOpenChange)

    await user.keyboard("{Escape}")

    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it("stays open on an Escape in a code editor panel", () => {
    const onOpenChange = jest.fn()
    renderClosureDialog(onOpenChange)
    const panel = document.createElement("div")
    panel.className = "cm-panel"
    screen.getByRole("dialog").appendChild(panel)

    fireEvent.keyDown(panel, { key: "Escape" })

    expect(onOpenChange).not.toHaveBeenCalled()
  })

  it("closes through the close button", () => {
    const onOpenChange = jest.fn()
    renderClosureDialog(onOpenChange)

    // Exact name: the footer submit button is also named "Close case".
    fireEvent.click(screen.getByRole("button", { name: "Close" }))

    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it("requires a verdict and submits the selection", async () => {
    const user = userEvent.setup()
    const onSubmit = jest.fn()
    render(
      <CaseClosureDialog
        open
        onOpenChange={jest.fn()}
        targetStatus="closed"
        requiredProperties={["verdict"]}
        requiredFields={[]}
        requiredDropdowns={[]}
        onSubmit={onSubmit}
      />
    )

    const submit = screen.getByRole("button", { name: "Close case" })
    expect(submit).toBeDisabled()
    await user.click(screen.getByRole("combobox", { name: /verdict/i }))
    await user.click(screen.getByRole("option", { name: "Unknown" }))
    await user.click(submit)

    expect(onSubmit).toHaveBeenCalledWith({
      verdict: "unknown",
      fields: {},
      dropdown_values: [],
    })
  })

  it("prefills an existing verdict when another requirement is missing", async () => {
    const user = userEvent.setup()
    const onSubmit = jest.fn()
    render(
      <CaseClosureDialog
        open
        onOpenChange={jest.fn()}
        targetStatus="resolved"
        requiredProperties={["verdict"]}
        requiredFields={requiredFields}
        requiredDropdowns={[]}
        currentVerdict="true_positive"
        onSubmit={onSubmit}
      />
    )

    expect(
      screen.getByRole("combobox", { name: /verdict/i })
    ).toHaveTextContent(/true positive/i)
    const submit = screen.getByRole("button", { name: "Resolve case" })
    expect(submit).toBeDisabled()
    await user.type(screen.getByRole("textbox"), "Confirmed")
    await user.click(submit)
    expect(onSubmit).toHaveBeenCalledWith({
      verdict: "true_positive",
      fields: { closure_reason: "Confirmed" },
      dropdown_values: [],
    })
  })

  it("omits verdict when it is not required", async () => {
    const user = userEvent.setup()
    const onSubmit = jest.fn()
    render(
      <CaseClosureDialog
        open
        onOpenChange={jest.fn()}
        targetStatus="closed"
        requiredFields={[]}
        requiredDropdowns={[]}
        currentVerdict="benign"
        onSubmit={onSubmit}
      />
    )

    expect(screen.queryByRole("combobox")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Close case" }))
    expect(onSubmit).toHaveBeenCalledWith({ fields: {}, dropdown_values: [] })
  })

  it("renders TEXT fields as auto-growing resizable textareas and submits multiline text", async () => {
    const user = userEvent.setup()
    const onSubmit = jest.fn()
    render(
      <CaseClosureDialog
        open
        onOpenChange={jest.fn()}
        targetStatus="closed"
        requiredFields={requiredFields}
        requiredDropdowns={[]}
        onSubmit={onSubmit}
      />
    )

    const textbox = screen.getByRole("textbox")
    expect(textbox.tagName).toBe("TEXTAREA")
    expect(textbox).toHaveAttribute("rows", "1")
    expect(textbox.className).toContain("resize-y")
    expect(textbox.className).toContain("[field-sizing:content]")

    await user.type(textbox, "Line 1{Enter}Line 2")
    await user.click(screen.getByRole("button", { name: "Close case" }))
    expect(onSubmit).toHaveBeenCalledWith({
      fields: { closure_reason: "Line 1\nLine 2" },
      dropdown_values: [],
    })
  })
})
