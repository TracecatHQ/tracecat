import { formatEntities, parseEntities } from "@/lib/knowledge-entities"

const RANGE = { type: "subnet", value: "203.0.113.0/24" } as const
const ROLE = {
  type: "resource_uid",
  value: "arn:aws:iam::123456789012:role/ci-*",
} as const

describe("knowledge entities text", () => {
  it("writes one entity per line and reads it back", () => {
    const text = formatEntities([RANGE, { type: "other", value: 'a "b" \\c' }])
    expect(text.split("\n")).toHaveLength(2)
    expect(parseEntities(text)).toEqual({
      entities: [RANGE, { type: "other", value: 'a "b" \\c' }],
      problems: [],
    })
  })

  it("skips blank lines", () => {
    expect(formatEntities([])).toBe("")
    expect(parseEntities(" \n")).toEqual({ entities: [], problems: [] })
    const text = `\n${formatEntities([RANGE])}\n\n  ${formatEntities([ROLE])}\n`
    expect(parseEntities(text)).toEqual({
      entities: [RANGE, ROLE],
      problems: [],
    })
  })

  it("names every broken line, counting blank ones", () => {
    const { entities, problems } = parseEntities(
      `${formatEntities([RANGE])}\n\n{"type": "hash", "value": "b"\n{"type": "hash"}`
    )
    expect(entities).toBeNull()
    expect(problems).toEqual([
      { line: 3, message: expect.stringContaining("not valid JSON") },
      { line: 4, message: '"value" is missing.' },
    ])
  })

  it.each([
    ["[", "Remove the square brackets"],
    ['[{"type": "hash", "value": "a"}]', "Remove the square brackets"],
    ['{"type": "hash", "value": "a"},', "Remove the comma"],
    ['"host"', "Write each entity as"],
    ['{"type": "host", "value": "a"}', '"host" is not an entity type'],
    ['{"value": "a"}', '"type" is missing'],
    ['{"type": "hash", "value": " "}', '"value" is missing'],
    ['{"type": "account_uid", "value": 1}', "must be text in quotes"],
    ['{"type": "hash", "value": "a", "note": ""}', '"note" is not a key'],
  ])("refuses %s", (text, message) => {
    expect(parseEntities(text)).toEqual({
      entities: null,
      problems: [{ line: 1, message: expect.stringContaining(message) }],
    })
  })

  it("keeps a refusal on its entity when it moves, and drops it on an edit", () => {
    const refused = [{ ...RANGE, message: "too broad" }]
    const text = formatEntities([ROLE, RANGE])
    expect(parseEntities(text, refused)).toEqual({
      entities: [ROLE, RANGE],
      problems: [{ line: 2, message: "too broad" }],
    })
    expect(parseEntities(text.replace("/24", "/28"), refused).problems).toEqual(
      []
    )
  })
})
