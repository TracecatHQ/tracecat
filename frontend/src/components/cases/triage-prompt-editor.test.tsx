import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseTriageSettingsRead } from "@/client"
import {
  MAX_PROMPT_CHARS,
  TriagePromptEditor,
} from "@/components/cases/triage-prompt-editor"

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

beforeEach(() => {
  jest.clearAllMocks()
  onSave.mockResolvedValue({})
})

describe("TriagePromptEditor", () => {
  it("starts from the default and saves an edit on blur", async () => {
    const editor = renderEditor()
    expect(editor).toHaveValue(DEFAULT)
    expect(
      screen.getByRole("button", { name: "Reset to default" })
    ).toBeDisabled()
    await userEvent.type(editor, " Be brief.")
    expect(onSave).not.toHaveBeenCalled()
    await userEvent.tab()
    expect(onSave).toHaveBeenCalledWith(`${DEFAULT} Be brief.`)
  })

  it("saves null when the text is the default again", async () => {
    const editor = renderEditor("Custom")
    fireEvent.change(editor, { target: { value: DEFAULT } })
    fireEvent.blur(editor)
    await waitFor(() => expect(onSave).toHaveBeenCalledWith(null))
  })

  it("inserts an expression without saving, and marks untrusted ones", async () => {
    const editor = renderEditor()
    await userEvent.click(
      screen.getByRole("button", { name: "Insert case.title" })
    )
    expect(editor).toHaveValue(DEFAULT + "${{ case.title }}")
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
    fireEvent.change(editor, { target: { value: "${{ case.nope }}" } })
    fireEvent.blur(editor)
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Expression 'case.nope' is not allowed"
    )
    expect(editor).toHaveValue("${{ case.nope }}")
  })

  it("blocks a prompt over the limit before sending it", () => {
    const editor = renderEditor()
    fireEvent.change(editor, {
      target: { value: "x".repeat(MAX_PROMPT_CHARS + 1) },
    })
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
