import {
  formatCaseFieldDisplayLabel,
  formatCaseFieldNumericDisplayValue,
  getCaseFieldEditorValue,
  isCustomFieldValueEmpty,
  orderCustomFieldsForDisplay,
  truncateLongTextPreview,
} from "@/lib/case-field-display"

describe("case field display formatting", () => {
  it("rounds numeric values for display without float artifacts", () => {
    expect(
      formatCaseFieldNumericDisplayValue("123.299999999999997157829056")
    ).toBe("123.3")
    expect(formatCaseFieldNumericDisplayValue(1.23456)).toBe("1.23456")
  })

  it("preserves exact short decimal strings", () => {
    expect(formatCaseFieldNumericDisplayValue("1.30")).toBe("1.30")
    expect(getCaseFieldEditorValue("1.30", "NUMERIC")).toBe("1.30")
  })

  it("formats numeric field labels without changing text fields", () => {
    expect(
      formatCaseFieldDisplayLabel("123.299999999999997157829056", "NUMERIC")
    ).toBe("123.3")
    expect(formatCaseFieldDisplayLabel("00123.4500", "TEXT")).toBe("00123.4500")
  })

  it("normalizes editor values for numeric fields", () => {
    expect(
      getCaseFieldEditorValue("123.299999999999997157829056", "NUMERIC")
    ).toBe("123.299999999999997157829056")
    expect(getCaseFieldEditorValue(7, "INTEGER")).toBe("7")
  })

  it("formats booleans and labeled objects for badges", () => {
    expect(formatCaseFieldDisplayLabel(true)).toBe("Yes")
    expect(
      formatCaseFieldDisplayLabel({
        label: "Apple",
        url: "https://example.com",
      })
    ).toBe("Apple")
  })
})

describe("isCustomFieldValueEmpty", () => {
  it("treats null, blank strings, and empty containers as empty", () => {
    expect(isCustomFieldValueEmpty(null)).toBe(true)
    expect(isCustomFieldValueEmpty(undefined)).toBe(true)
    expect(isCustomFieldValueEmpty("")).toBe(true)
    expect(isCustomFieldValueEmpty("   ")).toBe(true)
    expect(isCustomFieldValueEmpty([])).toBe(true)
    expect(isCustomFieldValueEmpty({})).toBe(true)
  })

  it("treats booleans and real values as non-empty", () => {
    expect(isCustomFieldValueEmpty(false)).toBe(false)
    expect(isCustomFieldValueEmpty(true)).toBe(false)
    expect(isCustomFieldValueEmpty(0)).toBe(false)
    expect(isCustomFieldValueEmpty("text")).toBe(false)
    expect(isCustomFieldValueEmpty(["a"])).toBe(false)
    expect(isCustomFieldValueEmpty({ a: 1 })).toBe(false)
  })
})

describe("orderCustomFieldsForDisplay", () => {
  // Interleaved so the partition assertions below are not vacuous: empties
  // (alpha, charlie, echo) alternate with non-empties (bravo, delta, foxtrot),
  // and `delta` holds `false` so booleans exercise the non-empty path.
  const fields = [
    { id: "alpha", value: "" },
    { id: "bravo", value: "filled" },
    { id: "charlie", value: null },
    { id: "delta", value: false },
    { id: "echo", value: [] },
    { id: "foxtrot", value: { key: "value" } },
  ]

  it("collapsed shows only non-empty fields in their original order", () => {
    expect(orderCustomFieldsForDisplay(fields, false).map((f) => f.id)).toEqual(
      ["bravo", "delta", "foxtrot"]
    )
  })

  it("expanded puts non-empty fields first, then empty ones, stably", () => {
    expect(orderCustomFieldsForDisplay(fields, true).map((f) => f.id)).toEqual([
      "bravo",
      "delta",
      "foxtrot",
      "alpha",
      "charlie",
      "echo",
    ])
  })

  it("treats whitespace-only strings and empty objects as empty", () => {
    const sparse = [
      { id: "ws", value: "   " },
      { id: "kept", value: "x" },
      { id: "obj", value: {} },
    ]

    expect(orderCustomFieldsForDisplay(sparse, false).map((f) => f.id)).toEqual(
      ["kept"]
    )
    expect(orderCustomFieldsForDisplay(sparse, true).map((f) => f.id)).toEqual([
      "kept",
      "ws",
      "obj",
    ])
  })
})

describe("truncateLongTextPreview", () => {
  it("returns short values unchanged", () => {
    expect(truncateLongTextPreview("  **Summary:** All clear  ", 100)).toEqual({
      preview: "**Summary:** All clear",
      truncated: false,
    })
  })

  it("truncates long text on a word boundary and appends an ellipsis", () => {
    const text = "alpha beta gamma delta epsilon zeta"
    const result = truncateLongTextPreview(text, 20)
    expect(result.truncated).toBe(true)
    expect(result.preview).toBe("alpha beta gamma…")
  })

  it("closes an unclosed fenced code block when truncating mid-block", () => {
    const text = '```json\n{"status": "ok", "detail": "long value here"}\n```'
    const result = truncateLongTextPreview(text, 30)
    expect(result.truncated).toBe(true)
    expect(result.preview.endsWith("\n```")).toBe(true)
  })

  it("places the ellipsis on a new line when truncating right after a closing fence", () => {
    const text = '```json\n{"a": 1}\n```\nfollowing paragraph text'
    const result = truncateLongTextPreview(text, 21)
    expect(result.truncated).toBe(true)
    expect(result.preview).toBe('```json\n{"a": 1}\n```\n…')
  })

  it("caps line-dense markdown by maxLines even when under maxChars", () => {
    const lines = Array.from({ length: 30 }, (_, i) => `line ${i + 1}`)
    const text = `\`\`\`\n${lines.join("\n")}\n\`\`\``
    const result = truncateLongTextPreview(text, 500, 10)
    expect(result.truncated).toBe(true)
    expect(result.preview.split("\n")).toHaveLength(11)
    expect(result.preview.endsWith("\n```")).toBe(true)
  })
})
