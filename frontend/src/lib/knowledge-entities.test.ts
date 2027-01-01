import { formatEntities, parseEntities } from "@/lib/knowledge-entities"

const RANGE = { type: "subnet", value: "203.0.113.0/24" } as const
const ROLE = {
  type: "resource_uid",
  value: "arn:aws:iam::123456789012:role/ci-*",
} as const

describe("knowledge entities JSON", () => {
  it("writes one entity per line and reads it back", () => {
    const text = formatEntities([RANGE, { type: "other", value: 'a "b" \\c' }])
    expect(text.split("\n")).toHaveLength(4)
    expect(parseEntities(text)).toEqual({
      entities: [RANGE, { type: "other", value: 'a "b" \\c' }],
      problems: [],
    })
  })

  it("reads no text as no entities", () => {
    expect(formatEntities([])).toBe("")
    expect(parseEntities(" \n")).toEqual({ entities: [], problems: [] })
  })

  it("points at the line where the JSON breaks", () => {
    const { entities, problems } = parseEntities(
      '[\n  {"type": "subnet", "value": "a"}\n  {"type": "hash", "value": "b"}\n]'
    )
    expect(entities).toBeNull()
    expect(problems).toEqual([
      expect.objectContaining({ index: null, line: 3 }),
    ])
    expect(problems[0].message).toMatch(/not valid JSON/)
  })

  it.each([
    ['{"type": "hash"}', "Put the entities in a list"],
    ['["host"]', "Write each entity as"],
    ['[{"type": "host", "value": "a"}]', '"host" is not an entity type'],
    ['[{"value": "a"}]', '"type" is missing'],
    ['[{"type": "hash", "value": " "}]', '"value" is missing'],
    ['[{"type": "account_uid", "value": 1}]', "must be text in quotes"],
    ['[{"type": "hash", "value": "a", "note": ""}]', '"note" is not a key'],
  ])("refuses %s", (text, message) => {
    const { entities, problems } = parseEntities(text)
    expect(entities).toBeNull()
    expect(problems).toHaveLength(1)
    expect(problems[0].message).toContain(message)
  })

  it("keeps a refusal on its entity when it moves, and drops it on an edit", () => {
    const refused = [{ ...RANGE, message: "too broad" }]
    const text = formatEntities([ROLE, RANGE])
    const { entities, problems } = parseEntities(text, refused)
    expect(entities).toHaveLength(2)
    expect(problems).toEqual([
      expect.objectContaining({ index: 1, line: 3, message: "too broad" }),
    ])
    expect(text.slice(problems[0].from, problems[0].to)).toBe(
      '{"type": "subnet", "value": "203.0.113.0/24"}'
    )
    expect(parseEntities(text.replace("/24", "/28"), refused).problems).toEqual(
      []
    )
  })
})
