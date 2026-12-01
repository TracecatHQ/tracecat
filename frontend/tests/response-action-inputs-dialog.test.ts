import { parseResponseActionInputs } from "@/components/response-actions/response-action-inputs-dialog"

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: () => null,
}))

describe("parseResponseActionInputs", () => {
  it("treats an empty document as no inputs", () => {
    expect(parseResponseActionInputs("")).toBeNull()
    expect(parseResponseActionInputs("  \n# only a comment\n")).toBeNull()
  })

  it("parses a mapping and keeps expressions as strings", () => {
    expect(
      parseResponseActionInputs("value: ${{ TRIGGER.case_id }}\nretries: 2\n")
    ).toEqual({ value: "${{ TRIGGER.case_id }}", retries: 2 })
  })

  it("rejects lists and scalars", () => {
    expect(() => parseResponseActionInputs("- a\n- b\n")).toThrow(/mapping/)
    expect(() => parseResponseActionInputs("just text")).toThrow(/mapping/)
  })
})
