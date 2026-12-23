import type { FilterMode } from "@/components/filters/filter-multi-select"

/** Client-side multi-value filter state supporting include and exclude ("not") modes. */
export interface MultiFilterState<T extends string = string> {
  values: T[]
  mode: FilterMode
}

/** Creates an empty multi-filter state in include mode. */
export function createEmptyMultiFilter<
  T extends string = string,
>(): MultiFilterState<T> {
  return { values: [], mode: "include" }
}

/** Returns true when a multi-filter has at least one selected value. */
export function isMultiFilterActive<T extends string>(
  filter: MultiFilterState<T>
): boolean {
  return filter.values.length > 0
}

/**
 * Checks whether a single value or array of values matches a multi-filter in
 * include ("is" / "is any of") or exclude ("is not" / "is none of") mode.
 */
export function matchesMultiFilter<T extends string>(
  itemValue: T | readonly T[] | null | undefined,
  filter: MultiFilterState<T>
): boolean {
  if (filter.values.length === 0) {
    return true
  }
  if (itemValue === null || itemValue === undefined) {
    return filter.mode === "exclude"
  }
  const matches =
    typeof itemValue === "string"
      ? filter.values.includes(itemValue)
      : itemValue.some((entry) => filter.values.includes(entry))
  return filter.mode === "exclude" ? !matches : matches
}

/**
 * Parses a TanStack Table column filter value into a {@link MultiFilterState}.
 * Accepts either the new `{ values, mode }` object or a legacy `string[]`.
 */
export function parseTableMultiFilterValue(raw: unknown): MultiFilterState {
  if (Array.isArray(raw)) {
    const values = raw.filter(
      (item): item is string => typeof item === "string"
    )
    return { values, mode: "include" }
  }
  if (
    typeof raw === "object" &&
    raw !== null &&
    "values" in raw &&
    Array.isArray(raw.values)
  ) {
    const values = raw.values.filter(
      (item): item is string => typeof item === "string"
    )
    const mode: FilterMode =
      "mode" in raw && raw.mode === "exclude" ? "exclude" : "include"
    return { values, mode }
  }
  return createEmptyMultiFilter()
}

/**
 * Serializes a {@link MultiFilterState} for TanStack Table column filters,
 * returning `undefined` when empty so `columnFilters` stays clean.
 */
export function toTableMultiFilterValue(
  state: MultiFilterState
): MultiFilterState | undefined {
  if (state.values.length === 0) {
    return undefined
  }
  return state
}

/**
 * Checks whether a raw TanStack Table column filter value is a multi-filter
 * value (`{ values, mode }` or legacy `string[]`), as opposed to a string
 * search query.
 */
export function isTableMultiFilterValue(raw: unknown): boolean {
  if (Array.isArray(raw)) {
    return true
  }
  return (
    typeof raw === "object" &&
    raw !== null &&
    "values" in raw &&
    Array.isArray(raw.values)
  )
}

/**
 * Checks whether a TanStack Table cell value (string or string[]) matches a
 * raw column filter value produced by {@link toTableMultiFilterValue}.
 */
export function matchesTableMultiFilter(
  cellValue: unknown,
  rawFilterValue: unknown
): boolean {
  const filter = parseTableMultiFilterValue(rawFilterValue)
  if (filter.values.length === 0) {
    return true
  }
  if (Array.isArray(cellValue)) {
    const strings = cellValue.filter(
      (entry): entry is string => typeof entry === "string"
    )
    return matchesMultiFilter(strings, filter)
  }
  if (typeof cellValue === "string") {
    return matchesMultiFilter(cellValue, filter)
  }
  return filter.mode === "exclude"
}
