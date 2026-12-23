import { act, renderHook } from "@testing-library/react"
import axios from "axios"
import type { ReactNode } from "react"
import {
  type CaseReadMinimal,
  type CasesSearchCaseAggregatesResponse,
  type CasesSearchCasesResponse,
  casesQueryCaseAggregates,
  casesQueryCases,
} from "@/client"
import { CancelablePromise } from "@/client/core/CancelablePromise"
import { useCases } from "@/hooks/use-cases"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { WorkspaceIdProvider } from "@/providers/workspace-id"

jest.mock("@/client", () => ({
  casesQueryCases: jest.fn(),
  casesQueryCaseAggregates: jest.fn(),
}))

const searchCases = jest.mocked(casesQueryCases)
const searchAggregates = jest.mocked(casesQueryCaseAggregates)

const WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
const OTHER_WORKSPACE_ID = "22222222-2222-4222-8222-222222222222"

const CASE: CaseReadMinimal = {
  id: "00000000-0000-4000-8000-000000000042",
  short_id: "CASE-0042",
  created_at: "2020-01-01T00:00:00Z",
  updated_at: "2020-01-01T00:00:00Z",
  summary: "Synthetic case",
  status: "new",
  priority: "low",
  severity: "low",
  dropdown_values: [],
  num_sub_cases: 0,
}

function setup(
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  }),
  { autoRefresh = false }: { autoRefresh?: boolean } = {}
) {
  let workspaceId = WORKSPACE_ID
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <WorkspaceIdProvider workspaceId={workspaceId}>
        {children}
      </WorkspaceIdProvider>
    </QueryClientProvider>
  )
  const hook = renderHook(() => useCases({ autoRefresh }), { wrapper })
  return {
    ...hook,
    client,
    changeWorkspace(nextWorkspaceId: string) {
      workspaceId = nextWorkspaceId
      hook.rerender()
    },
  }
}

async function advance(ms = 1) {
  await act(async () => {
    await jest.advanceTimersByTimeAsync(ms)
  })
}

function searchTerms(mock: jest.Mock) {
  return mock.mock.calls.map(([params]) => params.requestBody.search_term)
}

function resolved<T>(value: T) {
  return new CancelablePromise<T>((resolve) => resolve(value))
}

beforeEach(() => {
  jest.useFakeTimers()
  jest.clearAllMocks()
  window.localStorage.clear()
  searchCases.mockImplementation(() =>
    resolved<CasesSearchCasesResponse>({ items: [], has_more: false })
  )
  searchAggregates.mockImplementation(() =>
    resolved<CasesSearchCaseAggregatesResponse>({ total: 0, status_groups: {} })
  )
})

afterEach(() => {
  jest.restoreAllMocks()
  jest.useRealTimers()
})

it("debounces search requests while typing", async () => {
  const sdk = jest.requireActual<typeof import("@/client")>("@/client")
  searchCases.mockImplementation(sdk.casesQueryCases)
  searchAggregates.mockImplementation(sdk.casesQueryCaseAggregates)
  const transport = jest
    .spyOn(axios, "request")
    .mockImplementation(() => new Promise(() => undefined))
  const { result, unmount } = setup()
  await advance(1)
  expect(searchTerms(searchCases)).toEqual([undefined])

  for (const query of ["p", "po", "pow"]) {
    act(() => result.current.setSearchQuery(query))
    await advance(100)
  }
  act(() => result.current.setSearchQuery("powershell"))
  expect(result.current.filters.searchQuery).toBe("powershell")
  expect(result.current.appliedSearchQuery).toBe("")
  expect(result.current.isSearchPending).toBe(true)
  await advance(299)
  expect(searchTerms(searchCases)).toEqual([undefined])
  expect(searchTerms(searchAggregates)).toEqual([undefined])

  await advance(1)
  expect(searchTerms(searchCases)).toEqual([undefined, "powershell"])
  expect(searchTerms(searchAggregates)).toEqual([undefined, "powershell"])
  expect(result.current.appliedSearchQuery).toBe("powershell")
  expect(result.current.isSearchPending).toBe(false)

  const supersededSignals = transport.mock.calls
    .slice(-2)
    .map(([config]) => config.signal)
  expect(supersededSignals.map((signal) => signal?.aborted)).toEqual([
    false,
    false,
  ])
  act(() => result.current.setSearchQuery(CASE.short_id))
  await advance(299)
  expect(result.current.appliedSearchQuery).toBe("powershell")
  expect(supersededSignals.map((signal) => signal?.aborted)).toEqual([
    false,
    false,
  ])
  await advance(1)
  expect(supersededSignals.map((signal) => signal?.aborted)).toEqual([
    true,
    true,
  ])
  expect(searchCases).toHaveBeenLastCalledWith(
    expect.objectContaining({
      requestBody: expect.objectContaining({
        search_term: CASE.short_id,
        promote_exact_match: true,
      }),
    })
  )
  expect(searchAggregates).toHaveBeenLastCalledWith(
    expect.objectContaining({
      requestBody: expect.objectContaining({ search_term: CASE.short_id }),
    })
  )
  const activeSignals = transport.mock.calls
    .slice(-2)
    .map(([config]) => config.signal)
  act(() => result.current.setSearchQuery("pending text"))
  unmount()
  expect(activeSignals.map((signal) => signal?.aborted)).toEqual([true, true])
  await advance(500)
  expect(searchTerms(searchCases)).toEqual([
    undefined,
    "powershell",
    CASE.short_id,
  ])
})

it("applies a cleared search immediately", async () => {
  searchCases.mockImplementation((request) =>
    resolved<CasesSearchCasesResponse>({
      items: [
        {
          ...CASE,
          id: request.requestBody.cursor
            ? "00000000-0000-4000-8000-000000000043"
            : CASE.id,
        },
      ],
      has_more: !request.requestBody.cursor,
      next_cursor: request.requestBody.cursor ? null : "synthetic-cursor",
    })
  )
  const { result, client, unmount } = setup()
  await advance(1)
  act(() => result.current.setCreatedAfter({ type: "preset", value: null }))
  await advance(1)
  act(() => result.current.fetchNextPage())
  await advance(1)
  expect(result.current.cases).toHaveLength(2)
  const rowRequests = searchCases.mock.calls.length
  const countRequests = searchAggregates.mock.calls.length
  act(() => result.current.setSearchQuery(""))
  await advance(300)
  expect(result.current.cases).toHaveLength(2)
  expect(searchCases).toHaveBeenCalledTimes(rowRequests)
  expect(searchAggregates).toHaveBeenCalledTimes(countRequests)

  act(() => result.current.setSearchQuery("phishing"))
  await advance(300)
  await advance(1)
  act(() => result.current.fetchNextPage())
  await advance(1)
  expect(result.current.cases).toHaveLength(2)
  act(() => result.current.setSearchQuery("pending text"))
  await advance(100)
  searchCases.mockClear()
  act(() => result.current.setSearchQuery(""))
  expect(result.current.appliedSearchQuery).toBe("")
  expect(result.current.isSearchPending).toBe(false)
  await advance(1)
  expect(result.current.cases).toHaveLength(1)
  expect(searchCases).toHaveBeenLastCalledWith(
    expect.objectContaining({
      requestBody: expect.objectContaining({
        search_term: undefined,
        cursor: undefined,
      }),
    })
  )
  await advance(500)
  expect(searchTerms(searchCases)).toEqual([undefined])

  unmount()
  const remounted = setup(client)
  await advance(1)
  act(() => remounted.result.current.setSearchQuery("phishing"))
  await advance(300)
  await advance(1)
  expect(remounted.result.current.cases).toHaveLength(1)
  expect(searchCases).toHaveBeenLastCalledWith(
    expect.objectContaining({
      requestBody: expect.objectContaining({
        search_term: "phishing",
        cursor: undefined,
      }),
    })
  )
})

describe("case search aggregate counts", () => {
  it("opts out of row counts on initial and continuation pages and uses only aggregate totals", async () => {
    let resolveCounts!: (value: CasesSearchCaseAggregatesResponse) => void
    const counts = new CancelablePromise<CasesSearchCaseAggregatesResponse>(
      (resolve) => {
        resolveCounts = resolve
      }
    )
    jest.mocked(casesQueryCaseAggregates).mockImplementation(() => counts)
    jest.mocked(casesQueryCases).mockImplementation((request) =>
      resolved<CasesSearchCasesResponse>({
        items: [
          {
            ...CASE,
            id: request.requestBody.cursor
              ? "00000000-0000-4000-8000-000000000043"
              : CASE.id,
          },
        ],
        has_more: !request.requestBody.cursor,
        next_cursor: request.requestBody.cursor
          ? null
          : "synthetic-continuation",
        // A cached legacy page total must not become another count source.
        total_estimate: request.requestBody.cursor ? null : 999,
      })
    )
    const { result } = setup()
    await advance()
    expect(casesQueryCases).toHaveBeenCalledTimes(1)
    expect(casesQueryCaseAggregates).toHaveBeenCalledTimes(1)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          include_count: false,
          cursor: undefined,
        }),
      })
    )
    expect(result.current.totalFilteredCaseEstimate).toBeNull()
    act(() =>
      resolveCounts({
        total: 12,
        status_groups: { new: 12 },
      })
    )
    await advance()
    expect(result.current.totalFilteredCaseEstimate).toBe(12)
    expect(result.current.stageCounts?.new).toBe(12)
    act(() => result.current.fetchNextPage())
    await advance()
    expect(result.current.cases).toHaveLength(2)
    expect(casesQueryCases).toHaveBeenCalledTimes(2)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          include_count: false,
          cursor: "synthetic-continuation",
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenCalledTimes(1)
    expect(result.current.totalFilteredCaseEstimate).toBe(12)
    expect(result.current.stageCounts?.new).toBe(12)
  })

  it("asks rows and counts to cap broad matches and reports a capped total", async () => {
    jest.mocked(casesQueryCaseAggregates).mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: 10000,
        status_groups: null,
        capped: true,
      })
    )
    const { result } = setup()
    await advance()
    // A plain list load does not send the flag (undefined is dropped on the wire).
    expect(
      jest.mocked(casesQueryCases).mock.lastCall?.[0].requestBody
        .cap_broad_matches
    ).toBeUndefined()
    act(() => result.current.setSearchQuery("powershell"))
    await advance(300)
    for (const request of [casesQueryCases, casesQueryCaseAggregates]) {
      expect(request).toHaveBeenLastCalledWith(
        expect.objectContaining({
          requestBody: expect.objectContaining({
            search_term: "powershell",
            cap_broad_matches: true,
          }),
        })
      )
    }
    await advance()
    expect(result.current.totalFilteredCaseEstimate).toBe(10000)
    expect(result.current.isCountCapped).toBe(true)
    expect(result.current.stageCounts).toBeNull()
  })

  it("keeps successful rows when population counts exhaust retries", async () => {
    jest.mocked(casesQueryCases).mockImplementation(() =>
      resolved<CasesSearchCasesResponse>({
        items: [CASE],
        has_more: true,
        next_cursor: "synthetic-next-page",
        total_estimate: null,
      })
    )
    jest.mocked(casesQueryCaseAggregates).mockImplementation(
      () =>
        new CancelablePromise((_resolve, reject) =>
          reject(
            Object.assign(new Error("Synthetic count failure"), {
              status: 500,
            })
          )
        )
    )
    const { result } = setup()
    await advance(8000)
    expect(casesQueryCaseAggregates).toHaveBeenCalledTimes(4)
    expect(result.current).toMatchObject({
      cases: [CASE],
      error: null,
      isLoading: false,
      totalFilteredCaseEstimate: null,
      stageCounts: null,
      isCountsLoading: false,
      isCountsFetching: false,
      isCountsError: true,
    })
    act(() => result.current.setSearchQuery(CASE.short_id))
    await advance(300)
    expect(result.current).toMatchObject({ isCountsError: false })
  })

  it("discards stale totals after a successful count refresh fails", async () => {
    jest.mocked(casesQueryCaseAggregates).mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: 12,
        status_groups: { new: 12 },
      })
    )
    const { result } = setup()
    await advance()
    expect(result.current.totalFilteredCaseEstimate).toBe(12)
    jest.mocked(casesQueryCaseAggregates).mockImplementation(
      () =>
        new CancelablePromise((_resolve, reject) =>
          reject(
            Object.assign(new Error("Synthetic count refresh failure"), {
              status: 500,
            })
          )
        )
    )
    act(() => result.current.refetch())
    await advance(8000)
    expect(result.current.isCountsError).toBe(true)
    expect(result.current.totalFilteredCaseEstimate).toBeNull()
    expect(result.current.stageCounts).toBeNull()
  })
})

describe("case search ordering", () => {
  it.each(["assignee", "tags"] as const)(
    "requests global %s order and preserves it across loaded pages",
    async (field) => {
      const first: CaseReadMinimal = {
        ...CASE,
        assignee: {
          id: "00000000-0000-4000-8000-000000000001",
          email: "zulu@sorting.example.com",
          role: "basic",
          settings: {},
        },
        tags: [
          {
            id: "synthetic-tag-zulu",
            name: "Zulu",
            ref: "synthetic-zulu",
            color: null,
          },
          {
            id: "synthetic-tag-yankee",
            name: "Yankee",
            ref: "synthetic-yankee",
            color: null,
          },
        ],
      }
      const second: CaseReadMinimal = {
        ...CASE,
        id: "00000000-0000-4000-8000-000000000043",
        assignee: {
          id: "00000000-0000-4000-8000-000000000002",
          email: "alpha@sorting.example.com",
          role: "basic",
          settings: {},
        },
        tags: [
          {
            id: "synthetic-tag-bravo",
            name: "Bravo",
            ref: "synthetic-bravo",
            color: null,
          },
        ],
      }
      jest.mocked(casesQueryCases).mockImplementation((request) =>
        resolved<CasesSearchCasesResponse>({
          items: request.requestBody.cursor ? [second] : [first],
          has_more: !request.requestBody.cursor,
          next_cursor: request.requestBody.cursor
            ? null
            : "synthetic-sort-cursor",
          total_estimate: null,
        })
      )
      const { result } = setup()
      await advance()
      act(() => result.current.setSortBy({ field, direction: "asc" }))
      await advance()
      expect(result.current.cases).toEqual([first])
      expect(casesQueryCases).toHaveBeenLastCalledWith(
        expect.objectContaining({
          requestBody: expect.objectContaining({
            order_by: field,
            sort: "asc",
            include_count: false,
            cursor: undefined,
          }),
        })
      )
      act(() => result.current.fetchNextPage())
      await advance()
      expect(result.current.cases).toEqual([first, second])
      expect(casesQueryCases).toHaveBeenLastCalledWith(
        expect.objectContaining({
          requestBody: expect.objectContaining({
            order_by: field,
            sort: "asc",
            include_count: false,
            cursor: "synthetic-sort-cursor",
          }),
        })
      )
    }
  )

  it("keeps a single active sort when switching fields and clearing", async () => {
    const { result } = setup()
    await advance()
    act(() => result.current.setPrioritySortDirection("asc"))
    act(() => result.current.setAssigneeSortDirection("desc"))
    expect(result.current.filters.sortBy).toEqual({
      field: "assignee",
      direction: "desc",
    })
    expect(result.current.filters.prioritySortDirection).toBeNull()
    expect(result.current.filters.assigneeSortDirection).toBe("desc")
    act(() => result.current.setTagSortDirection("asc"))
    expect(result.current.filters.sortBy).toEqual({
      field: "tags",
      direction: "asc",
    })
    expect(result.current.filters.assigneeSortDirection).toBeNull()
    expect(result.current.filters.tagSortDirection).toBe("asc")
    act(() => result.current.setSeveritySortDirection("desc"))
    expect(result.current.filters.tagSortDirection).toBeNull()
    expect(result.current.filters.sortBy).toEqual({
      field: "severity",
      direction: "desc",
    })
    act(() => result.current.setSeveritySortDirection(null))
    expect(result.current.filters.sortBy).toEqual({
      field: "updated_at",
      direction: "desc",
    })
    expect(result.current.filters.prioritySortDirection).toBeNull()
    expect(result.current.filters.severitySortDirection).toBeNull()
    expect(result.current.filters.assigneeSortDirection).toBeNull()
    expect(result.current.filters.tagSortDirection).toBeNull()
  })

  it("normalizes competing persisted flags to the previous effective order", async () => {
    window.localStorage.setItem(
      `${WORKSPACE_ID}:cases-filters:v1`,
      JSON.stringify({
        sortBy: { field: "priority", direction: "desc" },
        prioritySortDirection: "desc",
        severitySortDirection: "asc",
        assigneeSortDirection: "asc",
        tagSortDirection: "desc",
      })
    )
    const { result, changeWorkspace } = setup()
    await advance()
    expect(result.current.filters.sortBy).toEqual({
      field: "assignee",
      direction: "asc",
    })
    expect(result.current.filters.assigneeSortDirection).toBe("asc")
    expect(result.current.filters.tagSortDirection).toBeNull()
    expect(result.current.filters.prioritySortDirection).toBeNull()
    expect(result.current.filters.severitySortDirection).toBeNull()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          order_by: "assignee",
          sort: "asc",
        }),
      })
    )
    window.localStorage.setItem(
      `${OTHER_WORKSPACE_ID}:cases-filters:v1`,
      JSON.stringify({
        searchQuery: "powershell",
        searchOrder: "relevance",
        sortBy: { field: "assignee", direction: "asc" },
        assigneeSortDirection: "asc",
      })
    )
    act(() => changeWorkspace(OTHER_WORKSPACE_ID))
    await advance()
    expect(result.current.filters.sortBy).toEqual({
      field: "relevance",
      direction: "desc",
    })
    expect(result.current.filters.prioritySortDirection).toBeNull()
    expect(result.current.filters.severitySortDirection).toBeNull()
    expect(result.current.filters.assigneeSortDirection).toBeNull()
    expect(result.current.filters.tagSortDirection).toBeNull()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          order_by: "relevance",
          sort: "desc",
        }),
      })
    )
    expect(
      JSON.parse(
        window.localStorage.getItem(`${OTHER_WORKSPACE_ID}:cases-filters:v1`) ??
          "{}"
      )
    ).toMatchObject({
      sortBy: { field: "assignee", direction: "asc" },
      assigneeSortDirection: "asc",
    })
    act(() => result.current.setSearchMode("literal"))
    await advance()
    expect(result.current.filters.assigneeSortDirection).toBe("asc")
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          order_by: "assignee",
          sort: "asc",
        }),
      })
    )
  })
})

describe("auto-refresh", () => {
  it("refreshes the plain list but not an applied keyword search", async () => {
    const { result } = setup(undefined, { autoRefresh: true })
    await advance()
    const listCalls = searchCases.mock.calls.length
    const listCountCalls = searchAggregates.mock.calls.length
    await advance(120_000)
    // The plain case list and its counts refresh on the interval.
    expect(searchCases.mock.calls.length).toBeGreaterThan(listCalls)
    expect(searchAggregates.mock.calls.length).toBeGreaterThan(listCountCalls)

    act(() => result.current.setSearchQuery("powershell"))
    await advance(301)
    expect(searchTerms(searchCases).at(-1)).toBe("powershell")
    const searchCalls = searchCases.mock.calls.length
    const countCalls = searchAggregates.mock.calls.length
    await advance(240_000)
    // A keyword search is not re-run while the user reads its results.
    expect(searchCases.mock.calls.length).toBe(searchCalls)
    expect(searchAggregates.mock.calls.length).toBe(countCalls)
  })
})

describe("case search modes", () => {
  it("applies lexical mode to rows/counts together and resets the cursor when mode changes", async () => {
    jest.mocked(casesQueryCases).mockImplementation(() =>
      resolved<CasesSearchCasesResponse>({
        items: [CASE],
        has_more: true,
        next_cursor: "synthetic-mode-cursor",
      })
    )
    const { result } = setup()
    await advance()
    act(() => result.current.setSearchQuery("powershell encoded"))
    await advance(301)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "powershell encoded",
          search_mode: "full_text",
          order_by: "relevance",
          sort: "desc",
          cursor: undefined,
          include_count: false,
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "powershell encoded",
          search_mode: "full_text",
        }),
      })
    )
    await advance(10)
    expect(result.current.hasNextPage).toBe(true)
    act(() => result.current.fetchNextPage())
    await advance()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          cursor: "synthetic-mode-cursor",
        }),
      })
    )
    act(() => result.current.setSearchMode("literal"))
    await advance()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_mode: "literal",
          order_by: "updated_at",
          cursor: undefined,
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({ search_mode: "literal" }),
      })
    )
    expect(result.current.filters.sortBy.field).toBe("updated_at")
  })

  it("preserves literal edge spaces and switches modes without applying pending input", async () => {
    const { result } = setup()
    await advance()
    act(() => {
      result.current.setSearchMode("literal")
      result.current.setSearchQuery(" foo ")
    })
    await advance(301)
    expect(result.current.appliedSearchQuery).toBe(" foo ")
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: " foo ",
          search_mode: "literal",
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: " foo ",
          search_mode: "literal",
        }),
      })
    )
    act(() => result.current.setSearchQuery(" bar "))
    await advance(100)
    act(() => result.current.setSearchMode("full_text"))
    await advance()
    expect(result.current.appliedSearchQuery).toBe("foo")
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "foo",
          search_mode: "full_text",
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "foo",
          search_mode: "full_text",
        }),
      })
    )
    await advance(301)
    expect(result.current.appliedSearchQuery).toBe("bar")
    act(() => result.current.setSearchMode("literal"))
    await advance()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: " bar ",
          search_mode: "literal",
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: " bar ",
          search_mode: "literal",
        }),
      })
    )
    act(() => result.current.setSearchQuery("   "))
    await advance()
    expect(result.current.appliedSearchQuery).toBe("")
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: undefined,
          search_mode: undefined,
        }),
      })
    )
  })

  it("does not send searches the API would reject", async () => {
    const { result } = setup()
    await advance()
    act(() => result.current.setSearchQuery("-"))
    await advance(301)
    expect(result.current.appliedSearchQuery).toBe("")
    expect(result.current.isSearchPending).toBe(false)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: undefined,
          search_mode: undefined,
        }),
      })
    )
    act(() => result.current.setSearchQuery("foo - bar"))
    await advance(301)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "foo - bar",
          search_mode: "full_text",
        }),
      })
    )
    act(() => {
      result.current.setSearchMode("literal")
      result.current.setSearchQuery(" ab ")
    })
    await advance(301)
    expect(result.current.appliedSearchQuery).toBe("")
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({ search_term: undefined }),
      })
    )
  })

  it("keeps an explicit default-column choice across terms and offers relevance again", async () => {
    const { result } = setup()
    await advance()
    act(() => {
      result.current.setSearchQuery("powershell")
      result.current.setSortBy({ field: "updated_at", direction: "desc" })
    })
    await advance(301)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_mode: "full_text",
          order_by: "updated_at",
        }),
      })
    )
    act(() => result.current.setSearchQuery("encoded"))
    await advance(301)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          order_by: "updated_at",
          search_term: "encoded",
        }),
      })
    )
    act(() => result.current.setPrioritySortDirection("asc"))
    expect(result.current.filters.prioritySortDirection).toBe("asc")
    act(() =>
      result.current.setSortBy({ field: "relevance", direction: "desc" })
    )
    await advance()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({ order_by: "relevance" }),
      })
    )
    expect(result.current.filters.prioritySortDirection).toBeNull()
    act(() => result.current.setSearchQuery(""))
    await advance()
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_mode: undefined,
          order_by: "updated_at",
        }),
      })
    )
  })

  it("keeps literal content matching and server-owned reference promotion together", async () => {
    const { result } = setup()
    await advance()
    act(() => {
      result.current.setSearchMode("literal")
      result.current.setSearchQuery("CASE-0042")
    })
    await advance(301)
    expect(casesQueryCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_mode: "literal",
          search_term: "CASE-0042",
          promote_exact_match: true,
          created_within: { amount: 1, unit: "month" },
          hierarchy: "all",
        }),
      })
    )
    expect(casesQueryCaseAggregates).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_mode: "literal",
          search_term: "CASE-0042",
        }),
      })
    )
    const stored = JSON.parse(
      window.localStorage.getItem(`${WORKSPACE_ID}:cases-filters:v1`) ?? "{}"
    )
    expect(stored.searchMode).toBe("literal")
  })
})

describe("per-status accordion queries (groupByStatus)", () => {
  function setupGrouped(
    initialExpanded: Array<
      | "new"
      | "in_progress"
      | "on_hold"
      | "resolved"
      | "closed"
      | "other"
      | "unknown"
    > = [],
    initialGroupByStatus = true
  ) {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    })
    let expandedStatusGroups = initialExpanded
    let groupByStatus = initialGroupByStatus
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <WorkspaceIdProvider workspaceId={WORKSPACE_ID}>
          {children}
        </WorkspaceIdProvider>
      </QueryClientProvider>
    )
    const hook = renderHook(
      () =>
        useCases({
          autoRefresh: false,
          groupByStatus,
          expandedStatusGroups,
        }),
      { wrapper }
    )
    return {
      ...hook,
      setExpanded(next: typeof initialExpanded) {
        expandedStatusGroups = next
        hook.rerender()
      },
      setGroupByStatus(next: boolean) {
        groupByStatus = next
        hook.rerender()
      },
    }
  }

  it("skips row queries when all status groups are collapsed", async () => {
    searchAggregates.mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: 20000,
        status_groups: { new: 12000, closed: 8000 },
      })
    )
    const { result } = setupGrouped([])
    await advance()

    expect(searchAggregates).toHaveBeenCalledTimes(1)
    expect(searchCases).not.toHaveBeenCalled()
    expect(result.current.statusGroupQueries).toBeDefined()
    expect(result.current.totalFilteredCaseEstimate).toBe(20000)
  })

  it("fetches only expanded status groups with status-scoped cursors", async () => {
    const closedCase1: CaseReadMinimal = {
      ...CASE,
      id: "00000000-0000-4000-8000-000000000101",
      short_id: "CASE-0101",
      status: "closed",
    }
    const closedCase2: CaseReadMinimal = {
      ...CASE,
      id: "00000000-0000-4000-8000-000000000102",
      short_id: "CASE-0102",
      status: "closed",
    }
    const resolvedCase: CaseReadMinimal = {
      ...CASE,
      id: "00000000-0000-4000-8000-000000000201",
      short_id: "CASE-0201",
      status: "resolved",
    }
    searchAggregates.mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: 20000,
        status_groups: { new: 10000, resolved: 5000, closed: 5000 },
      })
    )
    searchCases.mockImplementation(({ requestBody }) => {
      if (requestBody.status?.[0] === "closed") {
        if (requestBody.cursor === "closed-p2") {
          return resolved<CasesSearchCasesResponse>({
            items: [closedCase2],
            has_more: false,
          })
        }
        return resolved<CasesSearchCasesResponse>({
          items: [closedCase1],
          has_more: true,
          next_cursor: "closed-p2",
        })
      }
      if (requestBody.status?.[0] === "resolved") {
        return resolved<CasesSearchCasesResponse>({
          items: [resolvedCase],
          has_more: false,
        })
      }
      return resolved<CasesSearchCasesResponse>({ items: [], has_more: false })
    })

    const { result, setExpanded } = setupGrouped(["closed"])
    await advance()

    expect(searchCases).toHaveBeenCalledTimes(1)
    expect(searchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          status: ["closed"],
          include_count: false,
          order_by: "updated_at",
          cursor: undefined,
        }),
      })
    )
    expect(result.current.statusGroupQueries?.closed.cases).toEqual([
      closedCase1,
    ])
    expect(result.current.statusGroupQueries?.closed.hasNextPage).toBe(true)
    expect(result.current.statusGroupQueries?.new.cases).toEqual([])

    act(() => result.current.statusGroupQueries?.closed.fetchNextPage())
    await advance()

    expect(searchCases).toHaveBeenCalledTimes(2)
    expect(searchCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          status: ["closed"],
          cursor: "closed-p2",
        }),
      })
    )
    expect(result.current.statusGroupQueries?.closed.cases).toEqual([
      closedCase1,
      closedCase2,
    ])
    expect(result.current.statusGroupQueries?.closed.hasNextPage).toBe(false)

    act(() => setExpanded(["closed", "resolved"]))
    await advance()

    expect(searchCases).toHaveBeenCalledTimes(3)
    expect(searchCases).toHaveBeenLastCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          status: ["resolved"],
        }),
      })
    )
    expect(result.current.statusGroupQueries?.resolved.cases).toEqual([
      resolvedCase,
    ])
  })

  it("intersects expanded groups with status filters and skips zero-count groups", async () => {
    searchAggregates.mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: 10,
        status_groups: { new: 10, closed: 0 },
      })
    )
    const { result, setExpanded } = setupGrouped(["new"])
    await advance()

    expect(searchCases).toHaveBeenCalledTimes(1)
    expect(searchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({ status: ["new"] }),
      })
    )

    // Expanding a status whose aggregate count is already known to be 0 skips the request.
    act(() => setExpanded(["new", "closed"]))
    await advance()
    expect(searchCases).toHaveBeenCalledTimes(1)

    searchCases.mockClear()
    act(() => {
      result.current.setStatusMode("exclude")
      result.current.setStatusFilter(["new"])
    })
    await advance()

    // `new` is excluded by the filter; only allowed expanded group (`closed`) may be queried.
    const queriedStatuses = searchCases.mock.calls.map(
      ([params]) => params.requestBody.status?.[0]
    )
    expect(queriedStatuses).not.toContain("new")

    searchCases.mockClear()
    act(() => {
      result.current.setStatusMode("include")
      result.current.setStatusFilter(["resolved"])
    })
    await advance()

    // Neither `new` nor `closed` matches statusFilter=["resolved"].
    expect(searchCases).not.toHaveBeenCalled()
  })

  it("falls back to the shared stream during keyword search and in columns layout", async () => {
    const { result, setGroupByStatus } = setupGrouped(["new"], true)
    await advance()

    expect(result.current.statusGroupQueries).toBeDefined()
    searchCases.mockClear()

    act(() => result.current.setSearchQuery("CASE-0042"))
    await advance(301)

    expect(result.current.statusGroupQueries).toBeUndefined()
    expect(searchCases).toHaveBeenCalledWith(
      expect.objectContaining({
        requestBody: expect.objectContaining({
          search_term: "CASE-0042",
          promote_exact_match: true,
        }),
      })
    )

    act(() => result.current.setSearchQuery(""))
    await advance()
    expect(result.current.statusGroupQueries).toBeDefined()

    searchCases.mockClear()
    act(() => setGroupByStatus(false))
    await advance()

    expect(result.current.statusGroupQueries).toBeUndefined()
    expect(searchCases).toHaveBeenCalledTimes(1)
    const lastRequest = searchCases.mock.calls.at(-1)?.[0]?.requestBody
    expect(lastRequest?.status).toBeUndefined()
  })

  it("clears stale cached rows when an emptied status group drops to zero", async () => {
    const onHoldCase: CaseReadMinimal = {
      ...CASE,
      id: "00000000-0000-4000-8000-000000000301",
      short_id: "CASE-0301",
      status: "on_hold",
    }
    let onHoldCount = 1
    searchAggregates.mockImplementation(() =>
      resolved<CasesSearchCaseAggregatesResponse>({
        total: onHoldCount,
        status_groups: { on_hold: onHoldCount },
      })
    )
    searchCases.mockImplementation(() =>
      resolved<CasesSearchCasesResponse>({
        items: [onHoldCase],
        has_more: false,
      })
    )

    const { result, setExpanded } = setupGrouped(["on_hold"])
    await advance()
    expect(result.current.statusGroupQueries?.on_hold.cases).toEqual([
      onHoldCase,
    ])

    // Collapse, move the last case out (aggregate drops to 0), refetch, and reopen.
    act(() => setExpanded([]))
    onHoldCount = 0
    act(() => result.current.refetch())
    await advance()
    act(() => setExpanded(["on_hold"]))
    await advance()

    expect(result.current.statusGroupQueries?.on_hold.cases).toEqual([])
    expect(result.current.cases).toEqual([])
  })
})
