/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type {
  CaseReadMinimal,
  CaseStatus,
  CasesQueryCaseAggregatesResponse,
  CasesQueryCasesResponse,
} from "@/client"
import { casesQueryCaseAggregates, casesQueryCases } from "@/client"
import { useCases } from "@/hooks/use-cases"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/client", () => ({
  casesQueryCases: jest.fn(),
  casesQueryCaseAggregates: jest.fn(),
}))

const mockSearchCases = casesQueryCases as jest.MockedFunction<
  typeof casesQueryCases
>
const mockSearchCaseAggregates =
  casesQueryCaseAggregates as jest.MockedFunction<
    typeof casesQueryCaseAggregates
  >

function createPersistedFilters(overrides: Record<string, unknown> = {}) {
  return {
    searchQuery: "",
    sortBy: { field: "updated_at", direction: "desc" },
    statusFilter: [],
    statusMode: "include",
    priorityFilter: [],
    priorityMode: "include",
    prioritySortDirection: null,
    severityFilter: [],
    severityMode: "include",
    severitySortDirection: null,
    assigneeFilter: [],
    assigneeMode: "include",
    assigneeSortDirection: null,
    tagFilter: [],
    tagMode: "include",
    tagSortDirection: null,
    dropdownFilters: {},
    updatedAfter: { type: "preset", value: null },
    createdAfter: { type: "preset", value: "1m" },
    ...overrides,
  }
}

function createCase(index: number): CaseReadMinimal {
  const id = `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`
  return {
    id,
    short_id: `CASE-${String(index).padStart(4, "0")}`,
    created_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    summary: `Case ${index}`,
    status: "new",
    priority: "medium",
    severity: "low",
    assignee: null,
    tags: [],
    dropdown_values: [],
    num_tasks_completed: 0,
    num_tasks_total: 0,
    num_sub_cases: 0,
  }
}

function HookProbe() {
  const { cases, totalFilteredCaseEstimate, stageCounts } = useCases({
    autoRefresh: false,
  })

  return (
    <div>
      <span data-testid="rows">{cases.length}</span>
      <span data-testid="total">{totalFilteredCaseEstimate ?? -1}</span>
      <span data-testid="new-count">{stageCounts?.new ?? -1}</span>
    </div>
  )
}

function RequestedColumnsProbe() {
  const { cases } = useCases({
    autoRefresh: false,
    fieldIds: ["priority_reason"],
    durationDefinitionIds: ["time-to-close", "time-to-triage", "time-to-close"],
  })

  return <span data-testid="rows">{cases.length}</span>
}

const MANY_DURATION_IDS = Array.from(
  { length: 101 },
  (_, index) => `duration-${index}`
)

function ManyDurationsProbe() {
  const { cases } = useCases({
    autoRefresh: false,
    durationDefinitionIds: MANY_DURATION_IDS,
  })

  return <span data-testid="rows">{cases.length}</span>
}

const ALL_STATUSES: CaseStatus[] = [
  "unknown",
  "new",
  "in_progress",
  "on_hold",
  "resolved",
  "closed",
  "other",
]
const DEFAULT_SORT_FIELD = "updated_at"
const DEFAULT_SORT_DIRECTION = "desc"

function ImpossibleFilterProbe() {
  const {
    cases,
    totalFilteredCaseEstimate,
    stageCounts,
    setStatusFilter,
    setStatusMode,
  } = useCases({
    autoRefresh: false,
  })

  return (
    <div>
      <span data-testid="rows">{cases.length}</span>
      <span data-testid="total">{totalFilteredCaseEstimate ?? -1}</span>
      <span data-testid="new-count">{stageCounts?.new ?? -1}</span>
      <button
        onClick={() => {
          setStatusMode("exclude")
          setStatusFilter(ALL_STATUSES)
        }}
        type="button"
      >
        impossible-filter
      </button>
    </div>
  )
}

function SortStateProbe() {
  const { filters, setPrioritySortDirection, setSeveritySortDirection } =
    useCases({
      autoRefresh: false,
    })

  return (
    <div>
      <span data-testid="sort-field">{filters.sortBy.field}</span>
      <span data-testid="sort-direction">{filters.sortBy.direction}</span>
      <button onClick={() => setPrioritySortDirection("desc")} type="button">
        priority-sort
      </button>
      <button onClick={() => setPrioritySortDirection(null)} type="button">
        clear-priority-sort
      </button>
      <button onClick={() => setSeveritySortDirection("asc")} type="button">
        severity-sort
      </button>
      <button onClick={() => setSeveritySortDirection(null)} type="button">
        clear-severity-sort
      </button>
    </div>
  )
}

describe("useCases", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    window.localStorage.clear()
  })

  afterEach(() => {
    jest.restoreAllMocks()
    jest.useRealTimers()
  })

  it("uses paginated rows and separate global counts", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: Array.from({ length: 100 }, (_, index) => createCase(index + 1)),
      next_cursor: "cursor-page-2",
      prev_cursor: null,
      has_more: true,
      has_previous: false,
      total_estimate: 1000,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1000,
      status_groups: {
        new: 700,
        in_progress: 200,
        on_hold: 50,
        resolved: 40,
        other: 10,
      },
    }

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("100")
    })

    expect(screen.getByTestId("total")).toHaveTextContent("1000")
    expect(screen.getByTestId("new-count")).toHaveTextContent("700")

    // Ensure the hook does not walk every cursor page by default.
    expect(mockSearchCases).toHaveBeenCalledTimes(1)
    expect(mockSearchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          limit: 100,
        }),
      })
    )

    expect(mockSearchCaseAggregates).toHaveBeenCalledTimes(1)
    expect(mockSearchCaseAggregates).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
      })
    )
  })

  it("hydrates persisted filters before issuing case queries", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    window.localStorage.setItem(
      "workspace-1:cases-filters:v1",
      JSON.stringify(
        createPersistedFilters({
          searchQuery: "persisted query",
          updatedAfter: { type: "preset", value: "1w" },
        })
      )
    )

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    expect(mockSearchCases).toHaveBeenCalledTimes(1)
    expect(mockSearchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          search_term: "persisted query",
          updated_within: { amount: 1, unit: "week" },
        }),
      })
    )

    expect(mockSearchCaseAggregates).toHaveBeenCalledTimes(1)
    expect(mockSearchCaseAggregates).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          search_term: "persisted query",
          updated_within: { amount: 1, unit: "week" },
        }),
      })
    )
  })

  it("forwards selected field IDs and duration hydration flags", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <RequestedColumnsProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    expect(mockSearchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          field_ids: ["priority_reason"],
          include_durations: true,
          // Deduplicated and sorted, so the cache key is stable.
          duration_definition_ids: ["time-to-close", "time-to-triage"],
        }),
      })
    )
  })

  it("asks for every duration past the API's ID limit", async () => {
    mockSearchCases.mockResolvedValue({
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    } satisfies CasesQueryCasesResponse)
    mockSearchCaseAggregates.mockResolvedValue({
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    } satisfies CasesQueryCaseAggregatesResponse)

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <ManyDurationsProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    const { requestBody } = mockSearchCases.mock.calls[0][0]
    expect(requestBody.include_durations).toBe(true)
    expect(requestBody.duration_definition_ids).toBeUndefined()
  })

  it("does not expose cached default-query rows before persisted filters hydrate", () => {
    jest.useFakeTimers().setSystemTime(new Date("2026-03-12T12:00:00Z"))

    const cachedDefaultPage: CasesQueryCasesResponse = {
      items: [createCase(1), createCase(2)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 2,
    }

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    const defaultFiltersKey = JSON.stringify({
      apiQueryParams: {
        start_time: new Date("2026-02-10T12:00:00.000Z").toISOString(),
      },
      hasImpossibleEnumFilter: false,
    })
    const defaultRowsKey = JSON.stringify({
      filtersKey: defaultFiltersKey,
      orderBy: "updated_at",
      sort: "desc",
    })

    queryClient.setQueryData(["cases", "workspace-1", defaultRowsKey], {
      pages: [cachedDefaultPage],
      pageParams: [null],
    })
    queryClient.setQueryData(
      ["cases", "aggregate", "workspace-1", defaultFiltersKey],
      {
        total: 2,
        status_groups: {
          new: 2,
          in_progress: 0,
          on_hold: 0,
          resolved: 0,
          other: 0,
        },
      } satisfies CasesQueryCaseAggregatesResponse
    )

    window.localStorage.setItem(
      "workspace-1:cases-filters:v1",
      JSON.stringify(
        createPersistedFilters({
          searchQuery: "persisted query",
          updatedAfter: { type: "preset", value: "1w" },
        })
      )
    )

    mockSearchCases.mockImplementation(
      () => new Promise(() => undefined) as ReturnType<typeof casesQueryCases>
    )
    mockSearchCaseAggregates.mockImplementation(
      () =>
        new Promise(() => undefined) as ReturnType<
          typeof casesQueryCaseAggregates
        >
    )

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    expect(screen.getByTestId("rows")).toHaveTextContent("0")
    expect(screen.getByTestId("total")).toHaveTextContent("-1")
    expect(screen.getByTestId("new-count")).toHaveTextContent("-1")
  })

  it("falls back to defaults when localStorage access throws", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    const consoleErrorSpy = jest
      .spyOn(console, "error")
      .mockImplementation(() => undefined)
    const getItemSpy = jest
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError")
      })
    const setItemSpy = jest
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError")
      })
    const removeItemSpy = jest
      .spyOn(Storage.prototype, "removeItem")
      .mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError")
      })

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    expect(mockSearchCases).toHaveBeenCalledTimes(1)
    expect(mockSearchCaseAggregates).toHaveBeenCalledTimes(1)
    expect(consoleErrorSpy).toHaveBeenCalled()

    getItemSpy.mockRestore()
    setItemSpy.mockRestore()
    removeItemSpy.mockRestore()
    consoleErrorSpy.mockRestore()
  })

  it("sanitizes malformed persisted dropdown filters", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    window.localStorage.setItem(
      "workspace-1:cases-filters:v1",
      JSON.stringify(
        createPersistedFilters({
          dropdownFilters: {
            broken: null,
            invalidMode: {
              values: ["drop-me"],
              mode: "bogus",
              sortDirection: "asc",
            },
            invalidValues: {
              values: "drop-me",
              mode: "include",
              sortDirection: "desc",
            },
            valid: {
              values: ["keep-me"],
              mode: "include",
              sortDirection: "bogus",
            },
          },
        })
      )
    )

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    expect(mockSearchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          dropdown: ["valid:keep-me"],
        }),
      })
    )
    expect(mockSearchCaseAggregates).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          dropdown: ["valid:keep-me"],
        }),
      })
    )
  })

  it("sanitizes malformed persisted scalar filters", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    window.localStorage.setItem(
      "workspace-1:cases-filters:v1",
      JSON.stringify(
        createPersistedFilters({
          searchQuery: 42,
          sortBy: { field: "bad-field", direction: "up" },
          statusFilter: ["new", "bad-status", 99],
          statusMode: "bogus",
          assigneeFilter: ["user-1", 123],
          tagFilter: ["tag-1", null],
        })
      )
    )

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <HookProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    expect(mockSearchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          search_term: undefined,
          order_by: "updated_at",
          sort: "desc",
          status: ["new"],
          assignee_id: ["user-1"],
          tags: ["tag-1"],
        }),
      })
    )
    expect(mockSearchCaseAggregates).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-1",
        requestBody: expect.objectContaining({
          search_term: undefined,
          status: ["new"],
          assignee_id: ["user-1"],
          tags: ["tag-1"],
        }),
      })
    )
  })

  it("clears rows when enum exclude filters match no records", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <ImpossibleFilterProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("1")
    })

    fireEvent.click(screen.getByRole("button", { name: "impossible-filter" }))

    await waitFor(() => {
      expect(screen.getByTestId("rows")).toHaveTextContent("0")
    })

    expect(screen.getByTestId("total")).toHaveTextContent("0")
    expect(screen.getByTestId("new-count")).toHaveTextContent("0")
    expect(mockSearchCases).toHaveBeenCalledTimes(1)
    expect(mockSearchCaseAggregates).toHaveBeenCalledTimes(1)
  })

  it("resets sortBy when clearing priority or severity sorting", async () => {
    const firstPage: CasesQueryCasesResponse = {
      items: [createCase(1)],
      next_cursor: null,
      prev_cursor: null,
      has_more: false,
      has_previous: false,
      total_estimate: 1,
    }

    const aggregate: CasesQueryCaseAggregatesResponse = {
      total: 1,
      status_groups: {
        new: 1,
        in_progress: 0,
        on_hold: 0,
        resolved: 0,
        other: 0,
      },
    }

    mockSearchCases.mockResolvedValue(firstPage)
    mockSearchCaseAggregates.mockResolvedValue(aggregate)

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
        },
      },
    })

    render(
      <QueryClientProvider client={queryClient}>
        <SortStateProbe />
      </QueryClientProvider>
    )

    await waitFor(() => {
      expect(screen.getByTestId("sort-field")).toHaveTextContent(
        DEFAULT_SORT_FIELD
      )
    })

    fireEvent.click(screen.getByRole("button", { name: "priority-sort" }))
    await waitFor(() => {
      expect(screen.getByTestId("sort-field")).toHaveTextContent("priority")
      expect(screen.getByTestId("sort-direction")).toHaveTextContent("desc")
    })

    fireEvent.click(screen.getByRole("button", { name: "clear-priority-sort" }))
    await waitFor(() => {
      expect(screen.getByTestId("sort-field")).toHaveTextContent(
        DEFAULT_SORT_FIELD
      )
      expect(screen.getByTestId("sort-direction")).toHaveTextContent(
        DEFAULT_SORT_DIRECTION
      )
    })

    fireEvent.click(screen.getByRole("button", { name: "severity-sort" }))
    await waitFor(() => {
      expect(screen.getByTestId("sort-field")).toHaveTextContent("severity")
      expect(screen.getByTestId("sort-direction")).toHaveTextContent("asc")
    })

    fireEvent.click(screen.getByRole("button", { name: "clear-severity-sort" }))
    await waitFor(() => {
      expect(screen.getByTestId("sort-field")).toHaveTextContent(
        DEFAULT_SORT_FIELD
      )
      expect(screen.getByTestId("sort-direction")).toHaveTextContent(
        DEFAULT_SORT_DIRECTION
      )
    })
  })
})
