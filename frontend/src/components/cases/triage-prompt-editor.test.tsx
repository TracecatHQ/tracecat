import { EditorView } from "@codemirror/view"
import { act, fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseTriageSettingsRead } from "@/client"
import {
  MAX_PROMPT_CHARS,
  TriagePromptEditor,
} from "@/components/cases/triage-prompt-editor"

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const DEFAULT = "Triage case ${{ case.id }}."
const onSave = jest.fn()

function renderEditor(prompt_template: string | null = null) {
  render(
    <TriagePromptEditor
      onSave={onSave}
      settings={
        {
          prompt_template,
          default_prompt_template: DEFAULT,
          prompt_expressions: [
            {
              expression: "${{ case.id }}",
              name: "case.id",
              description: "The short id.",
              untrusted: false,
            },
            {
              expression: "${{ case.title }}",
              name: "case.title",
              description: "The title.",
              untrusted: true,
            },
          ],
        } as CaseTriageSettingsRead
      }
    />
  )
  return screen.getByRole("textbox", { name: "Triage prompt" })
}

function viewOf(editor: HTMLElement): EditorView {
  const view = EditorView.findFromDOM(editor)
  if (!view) {
    throw new Error("No editor")
  }
  return view
}

function textOf(editor: HTMLElement): string {
  return viewOf(editor).state.doc.toString()
}

/** Focus the editor, replace its text and optionally leave it. */
function edit(editor: HTMLElement, text: string) {
  const view = viewOf(editor)
  act(() => {
    view.focus()
    view.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: text },
      userEvent: "input",
    })
  })
}

beforeEach(() => {
  jest.clearAllMocks()
  onSave.mockResolvedValue({})
})

describe("TriagePromptEditor", () => {
  it("starts from the default and saves an edit on blur", async () => {
    const editor = renderEditor()
    expect(textOf(editor)).toBe(DEFAULT)
    expect(
      document.querySelector(".template-expression-highlight")
    ).toHaveTextContent("${{ case.id }}")
    expect(
      screen.getByRole("button", { name: "Reset to default" })
    ).toBeDisabled()
    edit(editor, `${DEFAULT} Be brief.`)
    expect(onSave).not.toHaveBeenCalled()
    fireEvent.blur(editor)
    expect(onSave).toHaveBeenCalledWith(`${DEFAULT} Be brief.`)
    expect(await screen.findByText("Default prompt")).toBeInTheDocument()
  })

  it("saves null when the text is the default again", async () => {
    const editor = renderEditor("Custom")
    edit(editor, DEFAULT)
    fireEvent.blur(editor)
    expect(onSave).toHaveBeenCalledWith(null)
    expect(await screen.findByText("Custom prompt")).toBeInTheDocument()
  })

  it("inserts an expression without saving, and marks untrusted ones", async () => {
    const editor = renderEditor()
    await userEvent.click(
      screen.getByRole("button", { name: "Insert case.title" })
    )
    expect(textOf(editor)).toBe(DEFAULT + "${{ case.title }}")
    expect(editor).toHaveFocus()
    expect(onSave).not.toHaveBeenCalled()
    expect(
      screen.getByRole("list", {
        name: "Case data, always wrapped as untrusted data",
      })
    ).toHaveTextContent("case.title")
  })

  it("keeps a refused prompt and shows the server's reasons", async () => {
    onSave.mockRejectedValue(
      Object.assign(new Error("Bad Request"), {
        body: { detail: "Expression 'case.nope' is not allowed" },
      })
    )
    const editor = renderEditor()
    edit(editor, "${{ case.nope }}")
    fireEvent.blur(editor)
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Expression 'case.nope' is not allowed"
    )
    expect(textOf(editor)).toBe("${{ case.nope }}")
    expect(editor).toHaveAttribute("aria-invalid", "true")
  })

  it("discards an edit on Escape", () => {
    const editor = renderEditor()
    edit(editor, "Something else")
    fireEvent.keyDown(editor, { key: "Escape" })
    expect(textOf(editor)).toBe(DEFAULT)
    fireEvent.blur(editor)
    expect(onSave).not.toHaveBeenCalled()
  })

  it("blocks a prompt over the limit before sending it", () => {
    const editor = renderEditor()
    edit(editor, "x".repeat(MAX_PROMPT_CHARS + 1))
    fireEvent.blur(editor)
    expect(screen.getByText("8,001 / 8,000")).toBeInTheDocument()
    expect(screen.getByRole("alert")).toHaveTextContent("longer than 8,000")
    expect(onSave).not.toHaveBeenCalled()
  })

  it("resets a custom prompt after confirmation", async () => {
    renderEditor("Custom")
    await userEvent.click(
      screen.getByRole("button", { name: "Reset to default" })
    )
    expect(onSave).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole("button", { name: "Reset" }))
    expect(onSave).toHaveBeenCalledWith(null)
  })
})
