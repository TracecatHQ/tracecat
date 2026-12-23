import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  isTableMultiFilterValue,
  matchesMultiFilter,
  matchesTableMultiFilter,
  parseTableMultiFilterValue,
  toTableMultiFilterValue,
} from "@/components/filters/multi-filter"

describe("multi-filter utilities", () => {
  test("createEmptyMultiFilter returns empty include state", () => {
    const empty = createEmptyMultiFilter()
    expect(empty).toEqual({ values: [], mode: "include" })
    expect(isMultiFilterActive(empty)).toBe(false)
  })

  test("matchesMultiFilter handles include and exclude for scalar values", () => {
    const include = { values: ["active", "pending"], mode: "include" as const }
    expect(matchesMultiFilter("active", include)).toBe(true)
    expect(matchesMultiFilter("disabled", include)).toBe(false)
    expect(matchesMultiFilter(null, include)).toBe(false)
    expect(matchesMultiFilter(undefined, include)).toBe(false)

    const exclude = { values: ["disabled"], mode: "exclude" as const }
    expect(matchesMultiFilter("active", exclude)).toBe(true)
    expect(matchesMultiFilter("disabled", exclude)).toBe(false)
    expect(matchesMultiFilter(null, exclude)).toBe(true)
    expect(matchesMultiFilter(undefined, exclude)).toBe(true)
  })

  test("matchesMultiFilter handles array values in include and exclude modes", () => {
    const include = { values: ["prod", "staging"], mode: "include" as const }
    expect(matchesMultiFilter(["dev", "prod"], include)).toBe(true)
    expect(matchesMultiFilter(["dev"], include)).toBe(false)
    expect(matchesMultiFilter([], include)).toBe(false)

    const exclude = { values: ["prod"], mode: "exclude" as const }
    expect(matchesMultiFilter(["dev", "staging"], exclude)).toBe(true)
    expect(matchesMultiFilter(["dev", "prod"], exclude)).toBe(false)
    expect(matchesMultiFilter([], exclude)).toBe(true)
  })

  test("parseTableMultiFilterValue and toTableMultiFilterValue round-trip and accept legacy arrays", () => {
    expect(parseTableMultiFilterValue(undefined)).toEqual({
      values: [],
      mode: "include",
    })
    expect(parseTableMultiFilterValue(["a", "b"])).toEqual({
      values: ["a", "b"],
      mode: "include",
    })
    expect(
      parseTableMultiFilterValue({ values: ["a"], mode: "exclude" })
    ).toEqual({
      values: ["a"],
      mode: "exclude",
    })
    expect(
      toTableMultiFilterValue({ values: [], mode: "exclude" })
    ).toBeUndefined()
    expect(toTableMultiFilterValue({ values: ["a"], mode: "exclude" })).toEqual(
      {
        values: ["a"],
        mode: "exclude",
      }
    )
  })

  test("isTableMultiFilterValue distinguishes string search from multi-filters", () => {
    expect(isTableMultiFilterValue("search query")).toBe(false)
    expect(isTableMultiFilterValue("")).toBe(false)
    expect(isTableMultiFilterValue(undefined)).toBe(false)
    expect(isTableMultiFilterValue(["a"])).toBe(true)
    expect(isTableMultiFilterValue({ values: ["a"], mode: "exclude" })).toBe(
      true
    )
  })

  test("matchesTableMultiFilter evaluates scalar and array cells", () => {
    const excludeDisabled = toTableMultiFilterValue({
      values: ["disabled"],
      mode: "exclude",
    })
    expect(matchesTableMultiFilter("active", excludeDisabled)).toBe(true)
    expect(matchesTableMultiFilter("disabled", excludeDisabled)).toBe(false)
    expect(
      matchesTableMultiFilter(["active", "disabled"], excludeDisabled)
    ).toBe(false)
    expect(matchesTableMultiFilter(null, excludeDisabled)).toBe(true)
  })
})
