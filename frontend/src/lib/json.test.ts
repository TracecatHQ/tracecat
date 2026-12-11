import { parseJson } from "@/lib/json"

describe("parseJson", () => {
  it("parses JSON objects, arrays, and primitives", () => {
    expect(parseJson('{"a":1,"b":[true,null,"ok"]}')).toEqual({
      a: 1,
      b: [true, null, "ok"],
    })
    expect(parseJson("42")).toBe(42)
    expect(parseJson("null")).toBeNull()
  })

  it("supports an optional reviver", () => {
    const parsed = parseJson('{"count":2}', (key, value) =>
      key === "count" && typeof value === "number" ? value * 10 : value
    )
    expect(parsed).toEqual({ count: 20 })
  })

  it("throws SyntaxError on invalid JSON", () => {
    expect(() => parseJson("{not-json")).toThrow(SyntaxError)
  })
})
