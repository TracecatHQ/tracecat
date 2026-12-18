/**
 * @jest-environment jsdom
 */

import { act, fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  JsonFieldDialog,
  LongTextFieldDialog,
} from "@/components/cases/case-field-kind-dialogs"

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

/**
 * Radix registers its outside-pointer listener inside a `setTimeout(..., 0)`,
 * so the dismissal assertions are only meaningful once that timer has run.
 */
async function flushOutsideListeners() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

function clickOutside() {
  fireEvent.pointerDown(document.body)
  fireEvent.click(document.body)
}

function renderLongTextDialog(onOpenChange: jest.Mock, onSave = jest.fn()) {
  return render(
    <LongTextFieldDialog
      open={true}
      onOpenChange={onOpenChange}
      fieldLabel="Analyst notes"
      initialValue="<p>hello</p>"
      onSave={onSave}
    />
  )
}

function renderJsonDialog(onOpenChange: jest.Mock, onSave = jest.fn()) {
  return render(
    <JsonFieldDialog
      open={true}
      onOpenChange={onOpenChange}
      fieldLabel="Raw payload"
      initialValue={{ alpha: 1 }}
      onSave={onSave}
    />
  )
}

const dialogCases: Array<{
  name: string
  editorLabel: string
  renderDialog: (onOpenChange: jest.Mock, onSave?: jest.Mock) => void
}> = [
  {
    name: "LongTextFieldDialog",
    editorLabel: "Rich text editor",
    renderDialog: renderLongTextDialog,
  },
  {
    name: "JsonFieldDialog",
    editorLabel: "JSON editor",
    renderDialog: renderJsonDialog,
  },
]

describe.each(dialogCases)("$name", ({ editorLabel, renderDialog }) => {
  it("has no cancel button", () => {
    renderDialog(jest.fn())

    expect(
      screen.queryByRole("button", { name: /cancel/i })
    ).not.toBeInTheDocument()
  })

  it("opens as a centered panel dialog, not a drawer", () => {
    renderDialog(jest.fn())

    const dialog = screen.getByRole("dialog")
    expect(dialog.className).toContain("left-1/2")
    expect(dialog.className).not.toContain("left-0")
  })

  it("does not close on a click outside", async () => {
    const onOpenChange = jest.fn()
    renderDialog(onOpenChange)
    await flushOutsideListeners()

    clickOutside()

    expect(onOpenChange).not.toHaveBeenCalled()
  })

  it("closes on Escape", async () => {
    const user = userEvent.setup()
    const onOpenChange = jest.fn()
    renderDialog(onOpenChange)

    await user.click(screen.getByRole("textbox", { name: editorLabel }))
    await user.keyboard("{Escape}")

    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it("closes through the close button", () => {
    const onOpenChange = jest.fn()
    renderDialog(onOpenChange)

    fireEvent.click(screen.getByRole("button", { name: /close/i }))

    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})

describe("saving", () => {
  it("saves the rich text draft and closes", async () => {
    const user = userEvent.setup()
    const onOpenChange = jest.fn()
    const onSave = jest.fn()
    renderLongTextDialog(onOpenChange, onSave)

    const editor = screen.getByRole("textbox", { name: "Rich text editor" })
    await user.clear(editor)
    await user.type(editor, "updated")
    await user.click(screen.getByRole("button", { name: "Save" }))

    expect(onSave).toHaveBeenCalledWith("updated")
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it("parses the JSON draft on save and blocks invalid JSON", async () => {
    const onOpenChange = jest.fn()
    const onSave = jest.fn()
    renderJsonDialog(onOpenChange, onSave)

    const editor = screen.getByRole("textbox", { name: "JSON editor" })
    fireEvent.change(editor, { target: { value: "{" } })
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled()

    fireEvent.change(editor, { target: { value: '{"beta": 2}' } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))

    expect(onSave).toHaveBeenCalledWith({ beta: 2 })
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})

describe("LongTextFieldDialog sizing", () => {
  it("uses xl panel height and max-w-5xl width matching diff viewers", () => {
    renderLongTextDialog(jest.fn())

    const dialog = screen.getByRole("dialog")
    expect(dialog.className).toContain("max-w-5xl")
    expect(dialog.className).toContain("840px")
  })
})
