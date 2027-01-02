import { CompletionContext } from "@codemirror/autocomplete"
import { EditorState } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import { completeNamedExpression } from "@/components/editor/codemirror/named-expressions"

const EXPRESSIONS = [{ name: "case.id", description: "The short id." }]

/** Accept the first completion at "|" and return the text after. */
function complete(text: string): string | null {
  const pos = text.indexOf("|")
  const doc = text.slice(0, pos) + text.slice(pos + 1)
  const state = EditorState.create({ doc })
  const result = completeNamedExpression(
    new CompletionContext(state, pos, false),
    EXPRESSIONS
  )
  if (!result) {
    return null
  }
  const [option] = result.options
  const view = new EditorView({ state })
  if (typeof option.apply === "function") {
    option.apply(view, option, result.from, pos)
  }
  const after = view.state.doc.toString()
  view.destroy()
  return after
}

describe("completeNamedExpression", () => {
  it.each([
    ["Triage @|", "Triage ${{ case.id }}"],
    ["Triage @case.| now", "Triage ${{ case.id }} now"],
    ["Triage ${{|}} now", "Triage ${{ case.id }} now"],
    ["Triage ${{ ca| }} now", "Triage ${{ case.id }} now"],
    ["Triage ${{ ca| now", "Triage ${{ case.id }} now"],
  ])("completes %s", (before, after) => {
    expect(complete(before)).toBe(after)
  })

  it("stays quiet in plain text", () => {
    expect(complete("Triage case| now")).toBeNull()
  })
})
