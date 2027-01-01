import type {
  CaseCriteria_Input,
  CaseCriteria_Output,
  CaseStatus,
  CaseVerdict,
  CaseViewDetail,
  CaseViewEmptyRules,
  CaseViewSort,
  RelativeTimeWindow,
} from "@/client"
import {
  type CaseSortField,
  type CaseSortValue,
  DEFAULT_CASE_SORT,
} from "@/components/cases/case-sort"
import {
  ALL_CASE_PRIORITIES,
  ALL_CASE_SEVERITIES,
  ALL_CASE_STATUSES,
  ALL_CASE_VERDICTS,
  type CaseDateFilterValue,
  type CaseDatePreset,
  type CaseTimeOfDayFilter,
  CURRENT_USER,
  DEFAULT_CASES_FILTERS,
  DEFAULT_DATE_FILTER,
  type DropdownFilterState,
  emptyRulesMatchNone,
  formatDropdownEntry,
  getCaseSearchTerm,
  normalizeTimeHHMM,
  parseDropdownEntry,
  presetToWindow,
  resolveEnumIncludeFilter,
  toEndOfDay,
  type UseCasesFilters,
} from "@/lib/case-query"

const DATE_PRESETS: NonNullable<CaseDatePreset>[] = ["1d", "3d", "1w", "1m"]

/**
 * Query fields the filter bar can show. Anything else in a view's query is
 * kept as-is in {@link CaseViewFilters.extraQuery} and shown read-only.
 */
const FILTER_BAR_FIELDS = new Set<keyof CaseCriteria_Output>([
  "search_term",
  "search_mode",
  "hierarchy",
  "status",
  "priority",
  "severity",
  "assignee_id",
  "exclude_assignee_id",
  "tags",
  "exclude_tags",
  "dropdown",
  "exclude_dropdown",
  "start_time",
  "end_time",
  "created_within",
  "created_time_of_day",
  "updated_after",
  "updated_before",
  "updated_within",
])

/** A view's matching criteria, as the API stores them. */
export type CaseViewQuery = CaseCriteria_Input

/** A view, split into what the filter bar shows and what it cannot. */
export interface CaseViewFilters {
  filters: UseCasesFilters
  /** Conditions the filter bar cannot show, sent with every request. */
  extraQuery: CaseViewQuery
  /** Short labels for {@link extraQuery}, such as "Created by me". */
  extraLabels: string[]
  /** Rules left empty by deletions. They match nothing until refilled. */
  emptyRules: CaseViewEmptyRules
  /** The view's query as it runs (deleted refs removed), for change tracking. */
  savedQuery: CaseViewQuery
  /** The view's order as it runs, for change tracking. */
  savedSort: { order_by: CaseSortField; sort: CaseViewSort }
}

function windowToPreset(window: RelativeTimeWindow): CaseDatePreset | null {
  for (const preset of DATE_PRESETS) {
    const candidate = presetToWindow(preset)
    if (candidate?.amount === window.amount && candidate.unit === window.unit) {
      return preset
    }
  }
  return null
}

function dateFilterToQuery(filter: CaseDateFilterValue): {
  window?: RelativeTimeWindow
  start?: string
  end?: string
} {
  if (filter.type === "preset") {
    const window = presetToWindow(filter.value)
    return window ? { window } : {}
  }
  return {
    start: filter.value.from?.toISOString(),
    end: filter.value.to
      ? toEndOfDay(filter.value.to).toISOString()
      : undefined,
  }
}

/** The advanced filter the verdict filter is sent and stored as. */
function verdictToQuery(verdicts: CaseVerdict[]): CaseViewQuery["filters"] {
  return { field: "verdict", op: "in", value: verdicts }
}

/**
 * The verdicts of an advanced filter that is only a verdict filter, or null
 * for any other filter, which the filter bar cannot show.
 */
function verdictFromQuery(
  filter: CaseCriteria_Output["filters"]
): CaseVerdict[] | null {
  if (
    !filter ||
    !("field" in filter) ||
    filter.field !== "verdict" ||
    filter.op !== "in" ||
    !Array.isArray(filter.value)
  ) {
    return null
  }
  const values = filter.value
  const verdicts = ALL_CASE_VERDICTS.filter((verdict) =>
    values.includes(verdict)
  )
  return verdicts.length === values.length ? verdicts : null
}

/**
 * Turn the filter bar's state into the query a saved view stores.
 *
 * Exclusions become the list of values to include, so the stored query has
 * one shape however the user picked it.
 */
export function filtersToViewQuery(filters: UseCasesFilters): CaseViewQuery {
  const query: CaseViewQuery = {}
  const searchMode = filters.searchMode ?? "full_text"
  const searchTerm = getCaseSearchTerm(filters.searchQuery, searchMode)
  if (searchTerm) {
    query.search_term = searchTerm
    query.search_mode = searchMode
  }
  const status = resolveEnumIncludeFilter(
    filters.statusFilter,
    filters.statusMode,
    ALL_CASE_STATUSES
  )
  const priority = resolveEnumIncludeFilter(
    filters.priorityFilter,
    filters.priorityMode,
    ALL_CASE_PRIORITIES
  )
  const severity = resolveEnumIncludeFilter(
    filters.severityFilter,
    filters.severityMode,
    ALL_CASE_SEVERITIES
  )
  if (status.values) query.status = status.values
  if (priority.values) query.priority = priority.values
  if (severity.values) query.severity = severity.values
  if (filters.verdictFilter.length > 0) {
    query.filters = verdictToQuery(filters.verdictFilter)
  }
  if (filters.assigneeFilter.length > 0) {
    if (filters.assigneeMode === "exclude") {
      query.exclude_assignee_id = filters.assigneeFilter
    } else {
      query.assignee_id = filters.assigneeFilter
    }
  }
  if (filters.tagFilter.length > 0) {
    if (filters.tagMode === "exclude") {
      query.exclude_tags = filters.tagFilter
    } else {
      query.tags = filters.tagFilter
    }
  }
  const dropdown = Object.entries(filters.dropdownFilters).flatMap(
    ([ref, state]) =>
      state.mode === "include"
        ? state.values.map((option) => formatDropdownEntry(ref, option))
        : []
  )
  if (dropdown.length > 0) query.dropdown = dropdown
  const excludeDropdown = Object.entries(filters.dropdownFilters).flatMap(
    ([ref, state]) =>
      state.mode === "exclude"
        ? state.values.map((option) => formatDropdownEntry(ref, option))
        : []
  )
  if (excludeDropdown.length > 0) query.exclude_dropdown = excludeDropdown

  const created = dateFilterToQuery(filters.createdAfter)
  if (created.window) query.created_within = created.window
  if (created.start) query.start_time = created.start
  if (created.end) query.end_time = created.end
  if (
    filters.createdTimeOfDay &&
    filters.createdTimeOfDay.start !== filters.createdTimeOfDay.end
  ) {
    query.created_time_of_day = {
      start: filters.createdTimeOfDay.start,
      end: filters.createdTimeOfDay.end,
      timezone: filters.createdTimeOfDay.timezone || "UTC",
    }
  }
  const updated = dateFilterToQuery(filters.updatedAfter)
  if (updated.window) query.updated_within = updated.window
  if (updated.start) query.updated_after = updated.start
  if (updated.end) query.updated_before = updated.end

  // An applied search always includes sub-cases, so save what was shown.
  if (!filters.includeSubCases && !searchTerm) query.hierarchy = "top_level"
  return query
}

/** Return the order a saved view stores for the filter bar's sort. */
export function sortToView(filters: UseCasesFilters): {
  order_by: CaseSortField
  sort: CaseViewSort
} {
  const searchMode = filters.searchMode ?? "full_text"
  // Relevance needs a full-text term the API will accept, the same term
  // filtersToViewQuery stores.
  if (
    filters.searchOrder === "relevance" &&
    searchMode === "full_text" &&
    getCaseSearchTerm(filters.searchQuery, searchMode)
  ) {
    return { order_by: "relevance", sort: "desc" }
  }
  return { order_by: filters.sortBy.field, sort: filters.sortBy.direction }
}

/**
 * The order a view runs in. With no saved order, the API sorts a full-text
 * search by relevance and anything else by creation time.
 */
function viewOrder(view: CaseViewDetail): CaseSortField {
  if (view.order_by) return view.order_by
  const { search_term, search_mode } = view.query
  return search_term && search_mode === "full_text" ? "relevance" : "created_at"
}

function viewSort(view: CaseViewDetail): CaseSortValue {
  const order = viewOrder(view)
  // Relevance is chosen through searchOrder; the column sort keeps its default.
  if (order === "relevance") {
    return DEFAULT_CASE_SORT
  }
  return { field: order, direction: view.sort ?? "desc" }
}

function dateFilterFromQuery(
  window: RelativeTimeWindow | null | undefined,
  start: string | null | undefined,
  end: string | null | undefined
): CaseDateFilterValue | null {
  if (window) {
    const preset = windowToPreset(window)
    return preset ? { type: "preset", value: preset } : null
  }
  if (start || end) {
    const from = start ? new Date(start) : undefined
    const to = end ? new Date(end) : undefined
    // The date picker works in whole local days and rounds the end to the
    // end of that day. Keep any other bounds exact, outside the picker.
    // The picker also needs a start date; an end-only range stays outside it.
    if (!from || !isLocalDayStart(from) || (to && !isLocalDayEnd(to))) {
      return null
    }
    return { type: "range", value: { from, to } }
  }
  return DEFAULT_DATE_FILTER
}

function isLocalDayStart(date: Date): boolean {
  return (
    date.getHours() === 0 &&
    date.getMinutes() === 0 &&
    date.getSeconds() === 0 &&
    date.getMilliseconds() === 0
  )
}

function isLocalDayEnd(date: Date): boolean {
  return toEndOfDay(date).getTime() === date.getTime()
}

function extraLabel(field: string, query: CaseCriteria_Output): string {
  switch (field) {
    case "created_by":
      return query.created_by?.length === 1 &&
        query.created_by[0] === CURRENT_USER
        ? "Created by me"
        : "Created by"
    case "filters":
      return "Advanced filters"
    case "search_columns":
      return `Searches ${query.search_columns?.join(" and ") ?? ""} only`
    default:
      return field.replaceAll("_", " ")
  }
}

function hasValue(value: unknown): boolean {
  if (value === null || value === undefined) return false
  if (Array.isArray(value)) return value.length > 0
  return true
}

/**
 * Split a view into filter-bar state and the conditions the bar cannot show.
 *
 * Statuses, priorities, and severities load as "include" lists. A relative
 * window that is not one of the filter-bar presets stays in `extraQuery`.
 */
export function viewToFilters(view: CaseViewDetail): CaseViewFilters {
  // The server has already removed deleted tags and options from the query
  // it returns for a single view, and lists rules left empty.
  const query: CaseCriteria_Output = view.query
  const extraQuery: Record<string, unknown> = {}
  const extraLabels: string[] = []
  const verdictFilter = verdictFromQuery(query.filters)
  for (const [field, value] of Object.entries(query)) {
    if (!hasValue(value)) continue
    if (field === "filters" && verdictFilter) continue
    if (!FILTER_BAR_FIELDS.has(field as keyof CaseCriteria_Output)) {
      extraQuery[field] = value
      extraLabels.push(extraLabel(field, query))
    }
  }

  let createdAfter = dateFilterFromQuery(
    query.created_within,
    query.start_time,
    query.end_time
  )
  if (createdAfter === null) {
    extraQuery.created_within = query.created_within
    extraQuery.start_time = query.start_time
    extraQuery.end_time = query.end_time
    extraLabels.push(
      query.created_within
        ? "Created in a custom window"
        : "Created in a fixed range"
    )
    createdAfter = DEFAULT_DATE_FILTER
  }
  let updatedAfter = dateFilterFromQuery(
    query.updated_within,
    query.updated_after,
    query.updated_before
  )
  if (updatedAfter === null) {
    extraQuery.updated_within = query.updated_within
    extraQuery.updated_after = query.updated_after
    extraQuery.updated_before = query.updated_before
    extraLabels.push(
      query.updated_within
        ? "Updated in a custom window"
        : "Updated in a fixed range"
    )
    updatedAfter = DEFAULT_DATE_FILTER
  }
  // A search with no mode uses the API's legacy substring matching, which the
  // search box cannot express, so keep it as a view condition.
  const legacySearch = Boolean(query.search_term) && !query.search_mode
  if (legacySearch) {
    extraQuery.search_term = query.search_term
    extraLabels.push(`Text contains "${query.search_term ?? ""}"`)
  }
  // A search always shows sub-cases in the filter bar. A view that searches
  // top-level cases only keeps that as a view condition.
  if (query.search_term && query.hierarchy === "top_level") {
    extraQuery.hierarchy = "top_level"
    extraLabels.push("Top-level cases only")
  }

  const dropdownFilters: Record<string, DropdownFilterState> = {}
  for (const entry of query.dropdown ?? []) {
    const parsed = parseDropdownEntry(entry)
    if (!parsed) continue
    const state = dropdownFilters[parsed.definition] ?? {
      values: [],
      mode: "include",
      sortDirection: null,
    }
    state.values.push(parsed.option)
    dropdownFilters[parsed.definition] = state
  }
  const emptiedDropdownRefs = new Set(view.empty_rules?.dropdown_refs ?? [])
  const extraExcludeDropdown: string[] = []
  for (const entry of query.exclude_dropdown ?? []) {
    const parsed = parseDropdownEntry(entry)
    if (!parsed) continue
    if (
      dropdownFilters[parsed.definition]?.mode === "include" ||
      emptiedDropdownRefs.has(parsed.definition)
    ) {
      // Keep the exclude side read-only when the same dropdown also has an
      // include rule (or an emptied include rule waiting for replacement).
      extraExcludeDropdown.push(entry)
      continue
    }
    const state = dropdownFilters[parsed.definition] ?? {
      values: [],
      mode: "exclude",
      sortDirection: null,
    }
    state.values.push(parsed.option)
    dropdownFilters[parsed.definition] = state
  }
  if (extraExcludeDropdown.length > 0) {
    extraQuery.exclude_dropdown = extraExcludeDropdown
    extraLabels.push("Excluding dropdown options")
  }

  let assigneeFilter = query.assignee_id ?? []
  let assigneeMode: "include" | "exclude" = "include"
  if (query.exclude_assignee_id && query.exclude_assignee_id.length > 0) {
    if (assigneeFilter.length === 0) {
      assigneeFilter = query.exclude_assignee_id
      assigneeMode = "exclude"
    } else {
      extraQuery.exclude_assignee_id = query.exclude_assignee_id
      extraLabels.push("Excluding assignees")
    }
  }

  let tagFilter = query.tags ?? []
  let tagMode: "include" | "exclude" = "include"
  if (query.exclude_tags && query.exclude_tags.length > 0) {
    if (tagFilter.length === 0 && !view.empty_rules?.tags) {
      tagFilter = query.exclude_tags
      tagMode = "exclude"
    } else {
      extraQuery.exclude_tags = query.exclude_tags
      extraLabels.push("Excluding tags")
    }
  }

  let createdTimeOfDay: CaseTimeOfDayFilter | null = null
  if (query.created_time_of_day) {
    const start = normalizeTimeHHMM(query.created_time_of_day.start)
    const end = normalizeTimeHHMM(query.created_time_of_day.end)
    if (start && end && start !== end) {
      createdTimeOfDay = {
        start,
        end,
        timezone: query.created_time_of_day.timezone || "UTC",
      }
    } else {
      extraQuery.created_time_of_day = query.created_time_of_day
      extraLabels.push(
        `Time of day ${query.created_time_of_day.start}–${query.created_time_of_day.end} ${query.created_time_of_day.timezone || "UTC"}`
      )
    }
  }

  const sortBy = viewSort(view)
  const filters: UseCasesFilters = {
    ...DEFAULT_CASES_FILTERS,
    searchQuery: legacySearch ? "" : (query.search_term ?? ""),
    searchMode: query.search_mode === "literal" ? "literal" : "full_text",
    searchOrder: viewOrder(view) === "relevance" ? "relevance" : "column",
    sortBy,
    statusFilter: (query.status ?? []) as CaseStatus[],
    priorityFilter: query.priority ?? [],
    severityFilter: query.severity ?? [],
    verdictFilter: verdictFilter ?? [],
    assigneeFilter,
    assigneeMode,
    tagFilter,
    tagMode,
    dropdownFilters,
    createdAfter,
    createdTimeOfDay,
    updatedAfter,
    includeSubCases: query.hierarchy !== "top_level",
    prioritySortDirection:
      sortBy.field === "priority" ? sortBy.direction : null,
    severitySortDirection:
      sortBy.field === "severity" ? sortBy.direction : null,
    assigneeSortDirection:
      sortBy.field === "assignee" ? sortBy.direction : null,
    tagSortDirection: sortBy.field === "tags" ? sortBy.direction : null,
  }
  return {
    filters,
    extraQuery: extraQuery as CaseViewQuery,
    extraLabels,
    emptyRules: view.empty_rules,
    savedQuery: query as CaseViewQuery,
    savedSort: sortToView(filters),
  }
}

/**
 * Combine a view's hidden conditions with the filter bar's query.
 *
 * A date the user sets in the filter bar replaces the view's own window.
 * A view's search columns narrow whatever the search box searches.
 */
export function mergeViewQuery(
  extraQuery: CaseViewQuery,
  barQuery: CaseViewQuery
): CaseViewQuery {
  const merged: CaseViewQuery = { ...extraQuery, ...barQuery }
  for (const field of [
    "exclude_dropdown",
    "exclude_tags",
    "exclude_assignee_id",
  ] as const) {
    const extraValues = extraQuery[field]
    const barValues = barQuery[field]
    if (extraValues?.length && barValues?.length) {
      merged[field] = Array.from(new Set([...extraValues, ...barValues]))
    }
  }
  if (extraQuery.filters && barQuery.filters) {
    merged.filters = { and: [extraQuery.filters, barQuery.filters] }
  }
  const groups: (keyof CaseViewQuery)[][] = [
    ["created_within", "start_time", "end_time"],
    ["updated_within", "updated_after", "updated_before"],
  ]
  for (const group of groups) {
    if (group.some((field) => barQuery[field] !== undefined)) {
      // The bar sets this group, so none of the view's own values remain.
      for (const field of group) {
        if (barQuery[field] === undefined) delete merged[field]
      }
    }
  }
  // Search columns need a search to narrow; the API rejects them alone.
  if (!merged.search_mode) delete merged.search_columns
  // A view's top-level-only rule belongs to its search. Without a search
  // in the bar, the sub-cases toggle decides.
  if (!barQuery.search_term && barQuery.hierarchy === undefined) {
    delete merged.hierarchy
  }
  // A parent's sub-cases cannot also be top-level only.
  if (merged.parent_id) delete merged.hierarchy
  return merged
}

/** Why a search matches no cases, or null when it can match some. */
export type NoMatchReason = "excluded" | "emptied"

/** The query a filter bar and view run, and whether it can match anything. */
export interface ViewSearch {
  query: CaseViewQuery
  noMatch: NoMatchReason | null
}

/**
 * Build the query the case list runs and a saved view stores.
 *
 * The list and the save button both use this, so what a view saves is
 * exactly what the list searched. A view's own conditions apply until the
 * filter bar sets the same group.
 */
export function buildViewSearch(
  filters: UseCasesFilters,
  view: CaseViewFilters | null | undefined
): ViewSearch {
  const query = mergeViewQuery(
    view?.extraQuery ?? {},
    filtersToViewQuery(filters)
  )
  const excludesEverything = [
    resolveEnumIncludeFilter(
      filters.statusFilter,
      filters.statusMode,
      ALL_CASE_STATUSES
    ),
    resolveEnumIncludeFilter(
      filters.priorityFilter,
      filters.priorityMode,
      ALL_CASE_PRIORITIES
    ),
    resolveEnumIncludeFilter(
      filters.severityFilter,
      filters.severityMode,
      ALL_CASE_SEVERITIES
    ),
  ].some((resolved) => resolved.matchesNone)
  if (excludesEverything) {
    return { query, noMatch: "excluded" }
  }
  if (view && emptyRulesMatchNone(view.emptyRules, filters)) {
    return { query, noMatch: "emptied" }
  }
  return { query, noMatch: null }
}

/**
 * Explain why a search cannot be saved, or return null.
 *
 * A search that matches nothing would be saved without its impossible rule
 * and match every case instead, so saving waits until it matches something.
 */
export function viewSaveBlocker(
  noMatch: NoMatchReason | null,
  emptyRules: CaseViewEmptyRules | undefined
): string | null {
  switch (noMatch) {
    case "excluded":
      return "These filters exclude every value, so they match no cases."
    case "emptied":
      // The filter bar cannot edit the advanced filter tree.
      return emptyRules?.filters
        ? "Its advanced filters name deleted tags or options. Fix them through the API."
        : "Pick new values for the deleted tags or options first."
    default:
      return null
  }
}

/** Order-insensitive JSON for comparing two queries. */
function canonical(value: unknown): unknown {
  if (Array.isArray(value)) {
    const items = value.map(canonical)
    return items.every((item) => typeof item !== "object" || item === null)
      ? [...items].sort()
      : items
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>)
      .filter(([, item]) => hasValue(item))
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, item]) => [key, canonical(item)])
    return Object.fromEntries(entries)
  }
  return value
}

function withoutDefaults(query: CaseViewQuery): CaseViewQuery {
  const { hierarchy, created_time_of_day, ...rest } = query
  const normalized: CaseViewQuery =
    hierarchy === "top_level" ? { ...rest, hierarchy } : { ...rest }
  if (created_time_of_day) {
    normalized.created_time_of_day = {
      start:
        normalizeTimeHHMM(created_time_of_day.start) ??
        created_time_of_day.start,
      end:
        normalizeTimeHHMM(created_time_of_day.end) ?? created_time_of_day.end,
      timezone: created_time_of_day.timezone || "UTC",
    }
  }
  return normalized
}

/** Whether two view queries match the same cases. */
export function viewQueriesEqual(a: CaseViewQuery, b: CaseViewQuery): boolean {
  return (
    JSON.stringify(canonical(withoutDefaults(a))) ===
    JSON.stringify(canonical(withoutDefaults(b)))
  )
}

/** Whether two column lists show the same columns in the same order. */
export function columnsEqual(
  a: string[] | null | undefined,
  b: string[] | null | undefined
): boolean {
  const left = a ?? []
  const right = b ?? []
  return (
    left.length === right.length &&
    left.every((column, index) => column === right[index])
  )
}
