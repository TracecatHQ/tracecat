import { parseTaskActionInputs } from "@/components/task-actions/task-action-inputs-dialog"

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: () => null,
}))

describe("parseTaskActionInputs", () => {
  it("treats an empty document as no inputs", () => {
    expect(parseTaskActionInputs("")).toBeNull()
    expect(parseTaskActionInputs("  \n# only a comment\n")).toBeNull()
  })

  it("parses a mapping and keeps expressions as strings", () => {
    expect(
      parseTaskActionInputs("value: ${{ TRIGGER.case_id }}\nretries: 2\n")
    ).toEqual({ value: "${{ TRIGGER.case_id }}", retries: 2 })
  })

  it("rejects lists and scalars", () => {
    expect(() => parseTaskActionInputs("- a\n- b\n")).toThrow(/mapping/)
    expect(() => parseTaskActionInputs("just text")).toThrow(/mapping/)
  })
})
