import type { CaseViewDetail, CaseViewEmptyRules } from "@/client"
import { DEFAULT_CASES_FILTERS, type UseCasesFilters } from "@/lib/case-query"
import {
  buildViewSearch,
  columnsEqual,
  filtersToViewQuery,
  mergeViewQuery,
  sortToView,
  viewQueriesEqual,
  viewSaveBlocker,
  viewToFilters,
} from "@/lib/case-views"

function blocker(
  filters: UseCasesFilters,
  emptyRules?: CaseViewEmptyRules
): string | null {
  const view = emptyRules
    ? viewToFilters(makeView({ empty_rules: emptyRules }))
    : null
  const { noMatch } = buildViewSearch(filters, view)
  return viewSaveBlocker(noMatch, emptyRules)
}

function makeView(overrides: Partial<CaseViewDetail>): CaseViewDetail {
  return {
    id: "00000000-0000-4000-8000-000000000001",
    kind: "custom",
    name: "Synthetic view",
    visibility: "personal",
    query: {},
    can_edit: true,
    stale_refs: [],
    empty_rules: { tags: false, dropdown_refs: [], filters: false },
    ...overrides,
  }
}

const PHISHING_FILTERS: UseCasesFilters = {
  ...DEFAULT_CASES_FILTERS,
  statusFilter: ["new", "in_progress"],
  assigneeFilter: ["me", "__UNASSIGNED__"],
  tagFilter: ["phishing"],
  dropdownFilters: {
    verdict: { values: ["malicious"], mode: "include", sortDirection: null },
  },
  createdAfter: { type: "preset", value: "1m" },
  sortBy: { field: "created_at", direction: "desc" },
  searchOrder: "column",
}

describe("filtersToViewQuery", () => {
  it("stores presets as relative windows the server resolves", () => {
    expect(filtersToViewQuery(PHISHING_FILTERS)).toEqual({
      status: ["new", "in_progress"],
      assignee_id: ["me", "__UNASSIGNED__"],
      tags: ["phishing"],
      dropdown: ["verdict:malicious"],
      created_within: { amount: 1, unit: "month" },
      hierarchy: "top_level",
    })
  })

  it("stores an exclusion as the statuses to include", () => {
    const query = filtersToViewQuery({
      ...DEFAULT_CASES_FILTERS,
      statusFilter: ["resolved", "closed"],
      statusMode: "exclude",
      createdAfter: { type: "preset", value: null },
    })

    expect(query.status).toEqual([
      "unknown",
      "new",
      "in_progress",
      "on_hold",
      "other",
    ])
  })
})

describe("viewToFilters", () => {
  it("round-trips filter-bar state through a saved view", () => {
    const query = filtersToViewQuery(PHISHING_FILTERS)
    const view = makeView({ query, ...sortToView(PHISHING_FILTERS) })

    const { filters, extraQuery, extraLabels } = viewToFilters(view)

    expect(viewQueriesEqual(filtersToViewQuery(filters), query)).toBe(true)
    expect(sortToView(filters)).toEqual(sortToView(PHISHING_FILTERS))
    expect(extraQuery).toEqual({})
    expect(extraLabels).toEqual([])
  })

  it("loads the Assigned to me view with sub-cases and no date filter", () => {
    const { filters } = viewToFilters(
      makeView({
        id: "assigned_to_me",
        kind: "builtin",
        // The built-in's real query: open statuses, no hierarchy (sub-cases).
        query: {
          assignee_id: ["me"],
          status: ["unknown", "new", "in_progress", "on_hold", "other"],
        },
        order_by: "created_at",
        sort: "desc",
      })
    )

    expect(filters.assigneeFilter).toEqual(["me"])
    expect(filters.statusFilter).toEqual([
      "unknown",
      "new",
      "in_progress",
      "on_hold",
      "other",
    ])
    expect(filters.includeSubCases).toBe(true)
    expect(filters.createdAfter).toEqual({ type: "preset", value: null })
    expect(filters.sortBy).toEqual({ field: "created_at", direction: "desc" })
  })

  it("round-trips a verdict filter as an advanced filter", () => {
    const query = filtersToViewQuery({
      ...DEFAULT_CASES_FILTERS,
      verdictFilter: ["unknown", "suspicious"],
    })
    expect(query.filters).toEqual({
      field: "verdict",
      op: "in",
      value: ["unknown", "suspicious"],
    })

    const view = viewToFilters(makeView({ query }))
    expect(view.filters.verdictFilter).toEqual(["unknown", "suspicious"])
    expect(view.extraQuery).toEqual({})
    expect(view.extraLabels).toEqual([])
  })

  it("keeps a view's advanced filter when a verdict filter is added", () => {
    const source = { field: "payload.source", op: "eq", value: "edr" } as const
    const view = viewToFilters(makeView({ query: { filters: source } }))
    const { query } = buildViewSearch(
      { ...view.filters, verdictFilter: ["suspicious"] },
      view
    )
    expect(query.filters).toEqual({
      and: [source, { field: "verdict", op: "in", value: ["suspicious"] }],
    })
  })

  it("keeps conditions the filter bar cannot show", () => {
    const { extraQuery, extraLabels } = viewToFilters(
      makeView({
        query: {
          created_by: ["me"],
          created_within: { amount: 14, unit: "day" },
          filters: { field: "payload.source", op: "eq", value: "edr" },
        },
      })
    )

    expect(extraQuery).toEqual({
      created_by: ["me"],
      created_within: { amount: 14, unit: "day" },
      filters: { field: "payload.source", op: "eq", value: "edr" },
    })
    expect(extraLabels).toEqual([
      "Created by me",
      "Advanced filters",
      "Created in a custom window",
    ])
  })
})

describe("viewQueriesEqual", () => {
  it("ignores value order, empty fields, and the default hierarchy", () => {
    expect(
      viewQueriesEqual(
        { status: ["new", "closed"], tags: [], hierarchy: "all" },
        { status: ["closed", "new"], search_term: null }
      )
    ).toBe(true)
  })

  it("notices a changed filter", () => {
    expect(
      viewQueriesEqual({ tags: ["phishing"] }, { tags: ["malware"] })
    ).toBe(false)
  })
})

describe("columnsEqual", () => {
  it("treats a missing list as no columns and respects order", () => {
    expect(columnsEqual(null, [])).toBe(true)
    expect(columnsEqual(["a", "b"], ["b", "a"])).toBe(false)
  })
})

describe("deleted tags and options", () => {
  it("uses the server's cleaned query and empty rules", () => {
    // The server returns the query without deleted values, and lists rules
    // that were left empty.
    const view = makeView({
      query: { tags: ["phishing"] },
      stale_refs: [{ kind: "dropdown", value: "verdict:gone" }],
      empty_rules: { tags: false, dropdown_refs: ["verdict"], filters: false },
    })
    const { filters, savedQuery, emptyRules } = viewToFilters(view)

    expect(filters.tagFilter).toEqual(["phishing"])
    expect(filters.dropdownFilters.verdict).toBeUndefined()
    expect(savedQuery).toEqual({ tags: ["phishing"] })
    expect(emptyRules?.dropdown_refs).toEqual(["verdict"])
  })

  it("blocks saving until an emptied rule gets new values", () => {
    const { filters, emptyRules } = viewToFilters(
      makeView({
        query: {},
        stale_refs: [{ kind: "tag", value: "retired" }],
        empty_rules: { tags: true, dropdown_refs: [], filters: false },
      })
    )

    expect(blocker(filters, emptyRules)).toMatch(/deleted tags/)
    expect(
      blocker({ ...filters, tagFilter: ["phishing"] }, emptyRules)
    ).toBeNull()
  })

  it("always blocks saving when the filter tree names something deleted", () => {
    const { filters, emptyRules } = viewToFilters(
      makeView({
        query: {},
        empty_rules: { tags: false, dropdown_refs: [], filters: true },
      })
    )

    expect(blocker(filters, emptyRules)).toMatch(/through the API/)
  })

  it("shows no read-only chips for a view in the server's shape", () => {
    const { extraLabels, extraQuery } = viewToFilters(
      makeView({
        query: {
          status: ["new"],
          created_by: null,
          filters: null,
          tags: [],
        },
      })
    )

    expect(extraLabels).toEqual([])
    expect(extraQuery).toEqual({})
  })
})

describe("mergeViewQuery search and hierarchy groups", () => {
  it("lets the sub-cases toggle decide once a view's search is cleared", () => {
    const view = makeView({
      query: {
        search_term: "phish",
        search_mode: "full_text",
        hierarchy: "top_level",
      },
    })
    const { extraQuery } = viewToFilters(view)

    expect(mergeViewQuery(extraQuery, { search_term: "phish" }).hierarchy).toBe(
      "top_level"
    )
    expect(mergeViewQuery(extraQuery, {}).hierarchy).toBeUndefined()
    expect(
      mergeViewQuery(extraQuery, { hierarchy: "top_level" }).hierarchy
    ).toBe("top_level")
  })

  it("sorts a view with no saved order and no search by creation time", () => {
    const { filters, savedSort } = viewToFilters(
      makeView({ query: { status: ["new"] } })
    )

    expect(filters.sortBy).toEqual({ field: "created_at", direction: "desc" })
    expect(savedSort).toEqual({ order_by: "created_at", sort: "desc" })
  })

  it("sorts a full-text view with no saved order by relevance", () => {
    const { filters, savedSort } = viewToFilters(
      makeView({ query: { search_term: "phish", search_mode: "full_text" } })
    )

    expect(filters.searchOrder).toBe("relevance")
    expect(savedSort).toEqual({ order_by: "relevance", sort: "desc" })
    expect(sortToView(filters)).toEqual(savedSort)
  })

  it("keeps a view's search columns on its own search", () => {
    const view = makeView({
      query: {
        search_term: "phish",
        search_mode: "full_text",
        search_columns: ["summary"],
      },
    })
    const { filters, extraQuery, extraLabels, savedQuery } = viewToFilters(view)
    const current = mergeViewQuery(extraQuery, filtersToViewQuery(filters))

    expect(extraLabels).toEqual(["Searches summary only"])
    expect(current.search_columns).toEqual(["summary"])
    expect(viewQueriesEqual(current, savedQuery)).toBe(true)
  })

  it("narrows a new search to the view's columns", () => {
    const merged = mergeViewQuery(
      { search_columns: ["summary"] },
      { search_term: "invoice", search_mode: "full_text" }
    )

    expect(merged.search_columns).toEqual(["summary"])
    expect(merged.search_term).toBe("invoice")
  })

  it("drops search columns when the search box is cleared", () => {
    const merged = mergeViewQuery({ search_columns: ["summary"] }, {})

    expect(merged.search_columns).toBeUndefined()
  })

  it("does not send top-level-only with a parent", () => {
    const merged = mergeViewQuery(
      { parent_id: "00000000-0000-4000-8000-000000000009" },
      { hierarchy: "top_level" }
    )

    expect(merged.hierarchy).toBeUndefined()
  })
})

describe("mergeViewQuery", () => {
  const custom = { created_within: { amount: 14, unit: "day" as const } }

  it("keeps a view's custom window when the filter bar sets no date", () => {
    expect(mergeViewQuery(custom, { tags: ["phishing"] })).toEqual({
      created_within: { amount: 14, unit: "day" },
      tags: ["phishing"],
    })
  })

  it("lets a filter-bar date replace the view's window", () => {
    const merged = mergeViewQuery(custom, {
      start_time: "2026-11-01T00:00:00.000Z",
    })

    expect(merged.created_within).toBeUndefined()
    expect(merged.start_time).toBe("2026-11-01T00:00:00.000Z")
  })
})

describe("viewSaveBlocker", () => {
  it("blocks saving a search that excludes every status", () => {
    const filters: UseCasesFilters = {
      ...DEFAULT_CASES_FILTERS,
      statusFilter: [
        "unknown",
        "new",
        "in_progress",
        "on_hold",
        "resolved",
        "closed",
        "other",
      ],
      statusMode: "exclude",
    }

    expect(blocker(filters)).toMatch(/match no cases/)
    expect(blocker(DEFAULT_CASES_FILTERS)).toBeNull()
  })
})

describe("view conditions the filter bar cannot show exactly", () => {
  it("keeps a search with no mode as legacy substring matching", () => {
    const { filters, extraQuery, extraLabels } = viewToFilters(
      makeView({ query: { search_term: "invoice" } })
    )

    expect(filters.searchQuery).toBe("")
    expect(extraQuery).toEqual({ search_term: "invoice" })
    expect(extraLabels).toEqual(['Text contains "invoice"'])
  })

  it("keeps an end time that is not the end of a local day", () => {
    const start = new Date(2026, 10, 1).toISOString()
    const end = new Date(2026, 10, 12, 10).toISOString()
    const { filters, extraQuery } = viewToFilters(
      makeView({ query: { start_time: start, end_time: end } })
    )

    expect(filters.createdAfter).toEqual({ type: "preset", value: null })
    expect(extraQuery.start_time).toBe(start)
    expect(extraQuery.end_time).toBe(end)
  })

  it("puts whole local days in the date picker", () => {
    const start = new Date(2026, 10, 1)
    const end = new Date(2026, 10, 12, 23, 59, 59, 999)
    const { filters, extraQuery } = viewToFilters(
      makeView({
        query: { start_time: start.toISOString(), end_time: end.toISOString() },
      })
    )

    expect(filters.createdAfter).toEqual({
      type: "range",
      value: { from: start, to: end },
    })
    expect(extraQuery).toEqual({})
  })

  it("lets a filter-bar date replace a view's fixed range", () => {
    const merged = mergeViewQuery(
      { start_time: "2026-11-01T10:00:00.000Z" },
      { created_within: { amount: 1, unit: "week" } }
    )

    expect(merged.start_time).toBeUndefined()
    expect(merged.created_within).toEqual({ amount: 1, unit: "week" })
  })
})

describe("filtersToViewQuery hierarchy", () => {
  it("saves a text search with sub-cases, as it was shown", () => {
    const query = filtersToViewQuery({
      ...DEFAULT_CASES_FILTERS,
      searchQuery: "phishing",
      includeSubCases: false,
    })

    expect(query.hierarchy).toBeUndefined()
  })
})

describe("exclude filters and time-of-day round-trip", () => {
  it("round-trips exclude tags, assignees, dropdowns, and time-of-day", () => {
    const query = filtersToViewQuery({
      ...DEFAULT_CASES_FILTERS,
      tagFilter: ["noisy"],
      tagMode: "exclude",
      assigneeFilter: ["unassigned"],
      assigneeMode: "exclude",
      dropdownFilters: {
        verdict: {
          values: ["false_positive"],
          mode: "exclude",
          sortDirection: null,
        },
      },
      createdTimeOfDay: {
        start: "09:00",
        end: "17:00",
        timezone: "America/New_York",
      },
    })

    expect(query.exclude_tags).toEqual(["noisy"])
    expect(query.tags).toBeUndefined()
    expect(query.exclude_assignee_id).toEqual(["unassigned"])
    expect(query.assignee_id).toBeUndefined()
    expect(query.exclude_dropdown).toEqual(["verdict:false_positive"])
    expect(query.dropdown).toBeUndefined()
    expect(query.created_time_of_day).toEqual({
      start: "09:00",
      end: "17:00",
      timezone: "America/New_York",
    })

    const { filters, extraQuery } = viewToFilters(
      makeView({
        query: {
          ...query,
          created_time_of_day: {
            start: "09:00:00",
            end: "17:00:00",
            timezone: "America/New_York",
          },
        },
      })
    )
    expect(extraQuery).toEqual({})
    expect(filters.tagFilter).toEqual(["noisy"])
    expect(filters.tagMode).toBe("exclude")
    expect(filters.assigneeFilter).toEqual(["unassigned"])
    expect(filters.assigneeMode).toBe("exclude")
    expect(filters.dropdownFilters.verdict).toEqual({
      values: ["false_positive"],
      mode: "exclude",
      sortDirection: null,
    })
    expect(filters.createdTimeOfDay).toEqual({
      start: "09:00",
      end: "17:00",
      timezone: "America/New_York",
    })
    expect(
      viewQueriesEqual(filtersToViewQuery(filters), {
        ...query,
        created_time_of_day: {
          start: "09:00:00",
          end: "17:00:00",
          timezone: "America/New_York",
        },
      })
    ).toBe(true)
  })

  it("keeps exclude_tags in extraQuery when a view also has include tags", () => {
    const { filters, extraQuery, extraLabels } = viewToFilters(
      makeView({
        query: {
          tags: ["phishing"],
          exclude_tags: ["noisy"],
        },
      })
    )

    expect(filters.tagFilter).toEqual(["phishing"])
    expect(filters.tagMode).toBe("include")
    expect(extraQuery).toEqual({ exclude_tags: ["noisy"] })
    expect(extraLabels).toContain("Excluding tags")
  })

  it("merges read-only and editable exclude_dropdown entries in mergeViewQuery", () => {
    const view = viewToFilters(
      makeView({
        query: {
          dropdown: ["env:prod"],
          exclude_dropdown: ["env:dev", "region:eu"],
        },
      })
    )

    expect(view.extraQuery.exclude_dropdown).toEqual(["env:dev"])
    expect(view.filters.dropdownFilters.region).toEqual({
      values: ["eu"],
      mode: "exclude",
      sortDirection: null,
    })

    const { query } = buildViewSearch(view.filters, view)
    expect(query.dropdown).toEqual(["env:prod"])
    expect(query.exclude_dropdown).toEqual(["env:dev", "region:eu"])
  })

  it("preserves sub-minute created_time_of_day bounds in extraQuery", () => {
    const window = {
      start: "09:00:10",
      end: "09:00:50",
      timezone: "UTC",
    }
    const view = viewToFilters(
      makeView({
        query: { created_time_of_day: window },
      })
    )

    expect(view.filters.createdTimeOfDay).toBeNull()
    expect(view.extraQuery.created_time_of_day).toEqual(window)
    expect(view.extraLabels).toContain("Time of day 09:00:10–09:00:50 UTC")

    const { query } = buildViewSearch(view.filters, view)
    expect(query.created_time_of_day).toEqual(window)
    expect(viewQueriesEqual(query, view.savedQuery)).toBe(true)
  })

  it("keeps empty_rules matching none when same-field exclusions survive", () => {
    const view = viewToFilters(
      makeView({
        query: {
          exclude_tags: ["noisy"],
          exclude_dropdown: ["env:dev"],
        },
        empty_rules: {
          tags: true,
          dropdown_refs: ["env"],
        },
      })
    )

    expect(view.filters.tagFilter).toEqual([])
    expect(view.extraQuery.exclude_tags).toEqual(["noisy"])
    expect(view.filters.dropdownFilters.env).toBeUndefined()
    expect(view.extraQuery.exclude_dropdown).toEqual(["env:dev"])

    const search = buildViewSearch(view.filters, view)
    expect(search.noMatch).toBe("emptied")

    // Switching the bar to exclude mode also does not satisfy an emptied include rule.
    const stillEmptied = buildViewSearch(
      {
        ...view.filters,
        tagFilter: ["other"],
        tagMode: "exclude",
      },
      view
    )
    expect(stillEmptied.noMatch).toBe("emptied")
  })
})
