import type { Filter_Input, TableColumnRead } from "@/client"
import {
  asUtcTimestamp,
  describeFilter,
  draftFromFilter,
  type FilterDraft,
  fieldOfApiError,
  filterableColumns,
  filterFromDraft,
  hasInexactNumber,
  localizeDraft,
  opsFor,
  validateDraft,
} from "@/components/triggers/table/table-filter"

const COLUMNS: TableColumnRead[] = [
  { id: "c1", name: "severity", type: "SELECT", options: ["low", "high"] },
  { id: "c2", name: "score", type: "INTEGER" },
  { id: "c3", name: "title", type: "TEXT" },
  { id: "c4", name: "resolved", type: "BOOLEAN" },
  { id: "c5", name: "due", type: "DATE" },
  { id: "c6", name: "raw", type: "JSONB" },
  { id: "c7", name: "labels", type: "MULTI_SELECT" },
]
const FILTER_COLUMNS = filterableColumns(COLUMNS)

function draft(conditions: Partial<FilterDraft["conditions"][number]>[]) {
  return {
    match: "and",
    conditions: conditions.map((each, index) => ({
      key: `k${index}`,
      field: "",
      op: "eq",
      value: "",
      values: [],
      ...each,
    })),
  } satisfies FilterDraft
}

describe("table trigger filters", () => {
  it("offers the columns and operations the API accepts", () => {
    expect(FILTER_COLUMNS.map((column) => column.name)).toEqual([
      "severity",
      "score",
      "title",
      "resolved",
      "due",
      "created_at",
      "updated_at",
    ])
    const byName = (name: string) =>
      FILTER_COLUMNS.find((column) => column.name === name)!
    expect(opsFor(byName("title"))).toEqual([
      "eq",
      "ne",
      "contains",
      "starts_with",
      "in",
      "not_in",
      "is_null",
      "is_not_null",
    ])
    expect(opsFor(byName("score"))).toContain("gte")
    expect(opsFor(byName("score"))).not.toContain("contains")
    expect(opsFor(byName("resolved"))).toEqual([
      "eq",
      "ne",
      "is_null",
      "is_not_null",
    ])
    expect(opsFor(byName("severity"))).not.toContain("gt")
    expect(opsFor(byName("created_at"))).toContain("lt")
  })

  it("builds the API's tree from the builder, typed by column", () => {
    const filter = filterFromDraft(
      draft([
        { field: "severity", op: "in", values: ["high", "low"] },
        { field: "score", op: "gte", value: "50" },
        { field: "resolved", op: "eq", value: "false" },
        { field: "title", op: "is_not_null" },
        { field: "due", op: "is_null" },
      ]),
      FILTER_COLUMNS
    )
    expect(filter).toEqual({
      and: [
        { field: "severity", op: "in", value: ["high", "low"] },
        { field: "score", op: "gte", value: 50 },
        { field: "resolved", op: "eq", value: false },
        { not: { field: "title", op: "is_null" } },
        { field: "due", op: "is_null" },
      ],
    })
  })

  it("sends one condition bare, none as null, and text a number can't read as typed", () => {
    expect(filterFromDraft(draft([]), FILTER_COLUMNS)).toBeNull()
    expect(
      filterFromDraft(
        draft([{ field: "score", op: "eq", value: "ten" }]),
        FILTER_COLUMNS
      )
    ).toEqual({ field: "score", op: "eq", value: "ten" })
  })

  it("reads a flat stored filter back into the builder", () => {
    const stored: Filter_Input = {
      or: [
        { field: "severity", op: "eq", value: "high" },
        { not: { field: "title", op: "is_null" } },
        { field: "score", op: "not_in", value: [1, 2] },
      ],
    }
    const read = draftFromFilter(stored)
    expect(read?.match).toBe("or")
    expect(
      read?.conditions.map(({ field, op, value, values }) => ({
        field,
        op,
        value,
        values,
      }))
    ).toEqual([
      { field: "severity", op: "eq", value: "high", values: [] },
      { field: "title", op: "is_not_null", value: "", values: [] },
      { field: "score", op: "not_in", value: "", values: ["1", "2"] },
    ])
    expect(read && filterFromDraft(read, FILTER_COLUMNS)).toEqual(stored)
  })

  it("sends a typed integer outside the safe range as text", () => {
    // 2^53 parses back to itself, but the browser can't hold the next one.
    expect(
      filterFromDraft(
        draft([{ field: "score", op: "eq", value: "9007199254740992" }]),
        FILTER_COLUMNS
      )
    ).toEqual({ field: "score", op: "eq", value: "9007199254740992" })
  })

  it("keeps text list values as typed, one per line", () => {
    expect(
      filterFromDraft(
        draft([{ field: "title", op: "in", values: [" pending ", "", "x"] }]),
        FILTER_COLUMNS
      )
    ).toEqual({ field: "title", op: "in", value: [" pending ", "x"] })
  })

  it("can't edit a list holding an empty or multi-line value", () => {
    expect(
      draftFromFilter({ field: "title", op: "not_in", value: ["a\nb", "c"] })
    ).toBeNull()
    expect(
      draftFromFilter({ field: "title", op: "in", value: ["", "c"] })
    ).toBeNull()
    expect(
      draftFromFilter({ field: "title", op: "not_in", value: ["a\rb", "c"] })
    ).toBeNull()
    expect(
      draftFromFilter({ field: "score", op: "in", value: [1, "1"] })
    ).toBeNull()
    for (const value of ["a\nb", "a\rb", "a\r\nb"]) {
      expect(draftFromFilter({ field: "title", op: "ne", value })).toBeNull()
    }
  })

  it("keeps a stored list, empty ones too, until it is changed", () => {
    for (const op of ["in", "not_in"] as const) {
      const read = draftFromFilter({ field: "title", op, value: [] })!
      expect(validateDraft(read, FILTER_COLUMNS)).toEqual({})
      expect(filterFromDraft(read, FILTER_COLUMNS)).toEqual({
        field: "title",
        op,
        value: [],
      })
    }
    const read = draftFromFilter({ field: "score", op: "in", value: [1, 2] })!
    const edited = {
      ...read,
      conditions: [{ ...read.conditions[0], values: ["1", "3"] }],
    }
    expect(filterFromDraft(edited, FILTER_COLUMNS)).toEqual({
      field: "score",
      op: "in",
      value: [1, 3],
    })
    const emptied = {
      ...read,
      conditions: [{ ...read.conditions[0], values: [] }],
    }
    expect(validateDraft(emptied, FILTER_COLUMNS)).toEqual({
      [read.conditions[0].key]: "Add at least one value.",
    })
  })

  it("keeps numbers JSON can't hold exactly as text", () => {
    const filter = filterFromDraft(
      draft([
        { field: "score", op: "eq", value: "9007199254740993" },
        { field: "score", op: "in", values: ["0.10000000000000000001", "7"] },
      ]),
      FILTER_COLUMNS
    )
    expect(filter).toEqual({
      and: [
        { field: "score", op: "eq", value: "9007199254740993" },
        { field: "score", op: "in", value: ["0.10000000000000000001", 7] },
      ],
    })
  })

  it("reads a stored value for the column's current type", () => {
    // `score` was an integer column when the filter was stored, then retyped.
    const read = draftFromFilter({ field: "score", op: "eq", value: 1 })!
    const asText = filterableColumns([
      { id: "c2", name: "score", type: "TEXT" },
    ])
    const edited = {
      ...read,
      conditions: [{ ...read.conditions[0], op: "contains" as const }],
    }
    expect(filterFromDraft(edited, asText)).toEqual({
      field: "score",
      op: "contains",
      value: "1",
    })
    // A stored list is re-read for the new type too.
    const list = draftFromFilter({ field: "score", op: "in", value: [1, 2] })!
    expect(filterFromDraft(list, asText)).toEqual({
      field: "score",
      op: "in",
      value: ["1", "2"],
    })
    // Unchanged on the same type, it goes back as stored.
    expect(filterFromDraft(read, FILTER_COLUMNS)).toEqual({
      field: "score",
      op: "eq",
      value: 1,
    })
  })

  it("reads a stored timestamp without an offset as UTC, as the API does", () => {
    // Checked on the text the browser parses, so the test machine's zone
    // doesn't matter.
    for (const value of [
      "2026-11-30T12:00:00",
      "2026-11-30t12:00:00",
      "2026-11-30 12:00:00",
    ]) {
      expect(asUtcTimestamp(value)).toBe("2026-11-30T12:00:00Z")
    }
    expect(asUtcTimestamp("2026-11-30 12:00")).toBe("2026-11-30T12:00Z")
    expect(asUtcTimestamp("2026-11-30T12:00:00.123456")).toBe(
      "2026-11-30T12:00:00.123456Z"
    )
    for (const value of [
      "2026-11-30T12:00:00Z",
      "2026-11-30T12:00:00+05:30",
      "2026-11-30",
      "soon",
    ]) {
      expect(asUtcTimestamp(value)).toBe(value)
    }
  })

  it("sends an unchanged stored timestamp back exactly as stored", () => {
    const columns = filterableColumns([
      ...COLUMNS,
      { id: "c8", name: "seen_at", type: "TIMESTAMPTZ" },
    ])
    const stored: Filter_Input = {
      and: [
        { field: "seen_at", op: "eq", value: "2026-11-30T12:00:00.123456Z" },
        { field: "score", op: "eq", value: 9007199254740991 },
      ],
    }
    const read = localizeDraft(draftFromFilter(stored)!, columns)
    // The input shows local time to the second.
    expect(read.conditions[0].value).toMatch(
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/
    )
    expect(filterFromDraft(read, columns)).toEqual(stored)

    // An edited timestamp is read from the input.
    const edited = {
      ...read,
      conditions: [
        { ...read.conditions[0], value: "2026-11-30T13:00:00" },
        read.conditions[1],
      ],
    }
    const sent = filterFromDraft(edited, columns) as {
      and: { value: string }[]
    }
    expect(sent.and[0].value).toBe(
      new Date("2026-11-30T13:00:00").toISOString()
    )
  })

  it("keeps a stored empty text value but asks for one on a new row", () => {
    const read = draftFromFilter({
      or: [
        { field: "title", op: "eq", value: "" },
        { field: "title", op: "ne", value: "  " },
      ],
    })!
    expect(validateDraft(read, FILTER_COLUMNS)).toEqual({})
    expect(filterFromDraft(read, FILTER_COLUMNS)).toEqual({
      or: [
        { field: "title", op: "eq", value: "" },
        { field: "title", op: "ne", value: "  " },
      ],
    })
    expect(
      validateDraft(
        draft([{ field: "title", op: "eq", value: "" }]),
        FILTER_COLUMNS
      )
    ).toEqual({ k0: "Enter a value." })
  })

  it("keeps a rounded stored integer as a number, so the guard sees it", () => {
    const read = draftFromFilter({
      field: "score",
      op: "eq",
      value: 2 ** 53 + 2,
    })!
    expect(hasInexactNumber(filterFromDraft(read, FILTER_COLUMNS))).toBe(true)
    // Also after the column became text.
    const asText = filterableColumns([
      { id: "c2", name: "score", type: "TEXT" },
    ])
    expect(hasInexactNumber(filterFromDraft(read, asText))).toBe(true)
  })

  it("spots a stored integer the browser already rounded", () => {
    expect(
      hasInexactNumber({
        and: [
          { field: "title", op: "eq", value: "x" },
          { not: { field: "score", op: "in", value: [1, 2 ** 53 + 2] } },
        ],
      })
    ).toBe(true)
    expect(
      hasInexactNumber({
        field: "score",
        op: "eq",
        value: Number.MAX_SAFE_INTEGER,
      })
    ).toBe(false)
    // Typed large numbers go as text, and decimals are not integers.
    expect(
      hasInexactNumber({ field: "score", op: "eq", value: "9007199254740993" })
    ).toBe(false)
    expect(hasInexactNumber({ field: "score", op: "gt", value: 1.5 })).toBe(
      false
    )
    expect(hasInexactNumber(null)).toBe(false)
  })

  it("can't edit nested groups or other negations", () => {
    expect(
      draftFromFilter({
        and: [
          { field: "score", op: "gt", value: 1 },
          {
            or: [
              { field: "severity", op: "eq", value: "high" },
              { field: "title", op: "contains", value: "x" },
            ],
          },
        ],
      })
    ).toBeNull()
    expect(
      draftFromFilter({ not: { field: "score", op: "eq", value: 1 } })
    ).toBeNull()
  })

  it("describes a filter in words, nested groups and deleted columns too", () => {
    expect(
      describeFilter({
        and: [
          { field: "severity", op: "eq", value: "high" },
          { field: "score", op: "gte", value: 50 },
          {
            or: [
              { not: { field: "title", op: "is_null" } },
              {
                field: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
                op: "in",
                value: ["a", "b"],
              },
            ],
          },
        ],
      })
    ).toBe(
      'severity is "high" and score ≥ 50 and (title is not empty or (deleted column) is any of "a", "b")'
    )
  })

  it("flags conditions the API would refuse before sending", () => {
    const errors = validateDraft(
      draft([
        { field: "" },
        { field: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b" },
        { field: "score", op: "eq", value: " " },
        { field: "severity", op: "in", values: [] },
        { field: "resolved", op: "contains", value: "x" },
        { field: "title", op: "is_null" },
      ]),
      FILTER_COLUMNS
    )
    expect(errors).toEqual({
      k0: "Pick a column.",
      k1: "This column no longer exists. Pick another column or remove this condition.",
      k2: "Enter a value.",
      k3: "Add at least one value.",
      k4: "Pick an operation.",
    })
  })

  it("finds the column an API validation error names", () => {
    expect(
      fieldOfApiError(
        "Invalid filter condition for field 'score' with operation 'gte': value is invalid for number"
      )
    ).toBe("score")
    expect(
      fieldOfApiError(
        `Invalid filter condition for field "it's" with operation 'eq': unknown field "it's"`
      )
    ).toBe("it's")
    expect(fieldOfApiError("Table not found")).toBeNull()
  })
})
