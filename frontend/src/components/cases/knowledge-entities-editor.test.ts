import { CompletionContext } from "@codemirror/autocomplete"
import { json } from "@codemirror/lang-json"
import { EditorState } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import { completeEntityTypes } from "@/components/cases/knowledge-entities-editor"

/** The completions at "|", and the text after accepting one of them. */
function completeAt(text: string, type = "resource_uid", explicit = false) {
  const pos = text.indexOf("|")
  const state = EditorState.create({
    doc: text.slice(0, pos) + text.slice(pos + 1),
    extensions: json(),
  })
  const result = completeEntityTypes(
    new CompletionContext(state, pos, explicit)
  )
  const option = result?.options.find(({ label }) => label === type)
  const view = new EditorView({ state })
  if (result && option && typeof option.apply === "function") {
    option.apply(view, option, result.from, pos)
  }
  const { doc, selection } = view.state
  const after = doc.toString()
  view.destroy()
  return {
    options: result?.options ?? [],
    after: `${after.slice(0, selection.main.head)}|${after.slice(selection.main.head)}`,
  }
}

describe("completeEntityTypes", () => {
  it("offers the 20 types inside a type, under their groups", () => {
    const { options } = completeAt('{"type": "|"}')
    expect(options).toHaveLength(20)
    expect(options.find(({ label }) => label === "resource_uid")).toEqual(
      expect.objectContaining({
        apply: "resource_uid",
        detail: "Cloud resource (ARN / Azure / GCP)",
        info: "Example: arn:aws:iam::123456789012:role/ci-*",
        section: { name: "Cloud", rank: 3 },
      })
    )
  })

  it("leaves values and keys alone", () => {
    expect(completeAt('{"type": "hash", "value": "|"}').options).toEqual([])
    expect(completeAt('{"|"}').options).toEqual([])
    expect(completeAt("|").options).toEqual([])
    expect(completeAt('{|"type": "hash"}').options).toEqual([])
    expect(completeAt('{"type": "hash", va|}').options).toEqual([])
  })

  it("writes a whole entity from an open brace", () => {
    expect(completeAt("{|}").after).toBe(
      '{"type": "resource_uid", "value": "|"}'
    )
  })

  it("finds a type by either of its names", () => {
    const labels = (text: string) =>
      completeAt(text).options.map(({ label }) => label)
    expect(labels('{"type": "reso|"}')).toEqual(["resource_uid"])
    expect(labels("{cloud|}")).toEqual(["resource_uid", "account_uid"])
    expect(labels("{cloud acc|}")).toEqual(["account_uid"])
    expect(completeAt("{reso|}").after).toBe(
      '{"type": "resource_uid", "value": "|"}'
    )
  })

  it("starts an empty line when asked, and leaves other lines alone", () => {
    const saved = '{"type": "hash", "value": "a"}'
    expect(completeAt(`${saved}\n|\n${saved}`, "hostname", true).after).toBe(
      `${saved}\n{"type": "hostname", "value": "|"}\n${saved}`
    )
    // The line above lost its end.
    expect(completeAt('{"type": "ha\n{"type": "|"}').options).toHaveLength(20)
  })
})
