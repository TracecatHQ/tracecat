import type { ToolCallRead, ToolInputRead } from "@/client"
import {
  buildHighlightView,
  buildInputView,
  filledColumns,
  formatCallDuration,
  formatResultValue,
  highlightedRowsNote,
  parseResultPath,
  truncatedResultNote,
} from "@/lib/triage-tool-calls"

function input(value: string): ToolInputRead {
  return {
    path: "$.query",
    label: "Query",
    value,
    truncated: false,
    source: "fallback",
  }
}

describe("parseResultPath", () => {
  it("reads keys, indexes and quoted keys", () => {
    expect(parseResultPath("$.data[2].src_ip")).toEqual(["data", 2, "src_ip"])
    expect(parseResultPath("$['a.b'][-1]")).toEqual(["a.b", -1])
  })
})

describe("formatResultValue", () => {
  it("never returns JSON", () => {
    expect(formatResultValue(null)).toBe("-")
    expect(formatResultValue(["a", 1, true])).toBe("a, 1, true")
    expect(formatResultValue({ city: "Paris", geo: { lat: 1 } })).toBe(
      "city: Paris, geo: 1 field"
    )
    expect(formatResultValue([{ a: 1 }, { a: 2 }])).toBe("2 items")
  })

  it("reads nested values that a tool returned as JSON text", () => {
    expect(formatResultValue('["a.exe", "b.exe"]')).toBe("a.exe, b.exe")
    expect(formatResultValue({ hashes: '{"a.exe": "305e"}' })).toBe(
      "hashes: 1 field"
    )
    expect(formatResultValue('{"a.exe": "305e"}')).toBe("a.exe: 305e")
    expect(formatResultValue("[not json")).toBe("[not json")
  })
})

describe("buildHighlightView", () => {
  it("puts rows and fields of rows in one table", () => {
    const view = buildHighlightView([
      { path: "$[0]", value: { host: "web-1", count: 4 } },
      { path: "$[3].host", value: "web-2" },
    ])
    expect(view.fields).toEqual([])
    expect(view.tables).toHaveLength(1)
    expect(view.tables[0].columns).toEqual(["host", "count"])
    expect(view.tables[0].rows.map((row) => row.cells)).toEqual([
      { host: "web-1", count: "4" },
      { host: "web-2" },
    ])
  })

  it("keeps rows of different lists in separate tables", () => {
    const view = buildHighlightView([
      { path: "$.users[0]", value: { name: "a" } },
      { path: "$.users[1]", value: { name: "b" } },
      { path: "$.hosts", value: [{ os: "linux" }, { os: "macos" }] },
    ])
    expect(view.tables.map((table) => table.path)).toEqual(["users", "hosts"])
  })

  it("shows a single row as fields", () => {
    const view = buildHighlightView([
      { path: "$[1]", value: { host: "web-1", owner: null } },
    ])
    expect(view.tables).toEqual([])
    expect(view.fields.map(({ label, value }) => [label, value])).toEqual([
      ["host", "web-1"],
      ["owner", "-"],
    ])
  })

  it("names nested values by their last key unless two share it", () => {
    const view = buildHighlightView([
      { path: "$.stats.malicious", value: 61 },
      { path: "$.owner.name", value: "a" },
      { path: "$.host.name", value: "b" },
    ])
    expect(view.fields.map((field) => field.label)).toEqual([
      "malicious",
      "owner.name",
      "host.name",
    ])
  })

  it("reads rows stored as lists of values", () => {
    const view = buildHighlightView([
      { path: "$.tables[0].rows[1]", value: ["web-1", 4] },
    ])
    expect(view.fields.map(({ label, value }) => [label, value])).toEqual([
      ["rows[1]", "web-1, 4"],
    ])
  })
})

describe("filledColumns", () => {
  it("drops columns that are empty in every row", () => {
    const [table] = buildHighlightView([
      { path: "$[0]", value: { a: 1, b: null } },
      { path: "$[1]", value: { a: 2, b: "" } },
    ]).tables
    expect(filledColumns(table)).toEqual(["a"])
  })
})

describe("buildInputView", () => {
  it("keeps a short value inline and collapses a long query", () => {
    expect(buildInputView(input("evil.example"))).toEqual({
      text: "evil.example",
      inline: true,
      collapsible: false,
    })
    const query = Array.from({ length: 12 }, (_, i) => `| line ${i}`).join("\n")
    expect(buildInputView(input(query))).toEqual({
      text: query,
      inline: false,
      collapsible: true,
    })
  })

  it("spells out list and object inputs", () => {
    expect(buildInputView(input('["1.1.1.1","8.8.8.8"]')).text).toBe(
      "1.1.1.1, 8.8.8.8"
    )
    expect(
      buildInputView(input('{"column":"host","value":"web-1"}')).text
    ).toBe("column: host\nvalue: web-1")
  })

  it("spells out the whole arguments when no single one is the input", () => {
    const value = '{"options":{"depth":2,"mode":"brief"},"verbose":true}'
    expect(
      buildInputView({ ...input(value), path: "$", label: "Arguments" }).text
    ).toBe("options: depth: 2, mode: brief\nverbose: true")
  })

  it("leaves text that only looks like JSON alone", () => {
    expect(buildInputView(input("[search index=main")).text).toBe(
      "[search index=main"
    )
  })
})

describe("formatCallDuration", () => {
  it("picks a readable unit", () => {
    expect(formatCallDuration(420)).toBe("420 ms")
    expect(formatCallDuration(2_400)).toBe("2.4 s")
    expect(formatCallDuration(102_000)).toBe("1m 42s")
  })
})

describe("truncatedResultNote", () => {
  const call = {
    result_truncated: true,
    result_kind: "table",
    result_size: 120,
  } as ToolCallRead

  it("says which rows or items are kept, and nothing for a whole result", () => {
    expect(truncatedResultNote(call, [{}, {}])).toBe("Rows 1-2 of 120 shown")
    expect(
      truncatedResultNote({ ...call, result_kind: "list" }, ["a", "b"])
    ).toBe("Items 1-2 of 120 shown")
    expect(truncatedResultNote(call, "text")).toBe(
      "Long values are cut to the stored size"
    )
    expect(
      truncatedResultNote({ ...call, result_truncated: false }, [])
    ).toBeNull()
  })
})

describe("column order", () => {
  it("follows the tool's columns, whichever fields are highlighted first", () => {
    const view = buildHighlightView(
      [
        { path: "$[3].host", value: "web-2" },
        { path: "$[0]", value: { extra: 1, host: "web-1", hits: 4 } },
      ],
      ["hits", "host"]
    )
    expect(view.tables[0].columns).toEqual(["hits", "host", "extra"])

    const single = buildHighlightView(
      [
        { path: "$[0].host", value: "web-1" },
        { path: "$[0].hits", value: 4 },
      ],
      ["hits", "host"]
    )
    expect(single.fields.map((field) => field.label)).toEqual(["hits", "host"])
  })
})

describe("highlightedRowsNote", () => {
  const call = { result_kind: "table", result_size: 9 } as ToolCallRead
  const rows = (path: string, indexes: number[]) =>
    buildHighlightView(
      indexes.map((index) => ({ path: `${path}[${index}]`, value: { a: 1 } }))
    )

  it("says when a card holds only some of the result's rows", () => {
    expect(highlightedRowsNote(call, rows("$", [0, 5]))).toBe(
      "2 of 9 rows shown"
    )
    expect(highlightedRowsNote(call, rows("$", [3]))).toBe("1 of 9 rows shown")
    expect(
      highlightedRowsNote({ ...call, result_size: 2 }, rows("$", [0, 1]))
    ).toBeNull()
    expect(highlightedRowsNote(call, rows("$.data", [0, 1]))).toBeNull()
  })
})
