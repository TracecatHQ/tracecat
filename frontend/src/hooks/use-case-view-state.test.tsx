import { act, renderHook } from "@testing-library/react"
import {
  type ActiveCaseView,
  useCaseViewControls,
} from "@/hooks/use-case-view-state"
import { DEFAULT_CASES_FILTERS } from "@/lib/case-query"

jest.mock("@/hooks/use-case-views", () => ({
  useCaseView: () => ({ data: undefined, isLoading: false, isError: false }),
  useCaseViewMutations: () => ({
    createView: { mutateAsync: jest.fn(), isPending: false },
    updateView: { mutateAsync: jest.fn(), isPending: false },
  }),
}))

const WORKSPACE_ID = "workspace-1"
const STORAGE_KEY = `${WORKSPACE_ID}:cases-filters:v1`

function createActiveView(
  overrides: Partial<ActiveCaseView> = {}
): ActiveCaseView {
  return {
    viewId: null,
    view: null,
    mapped: null,
    isLoading: false,
    isError: false,
    isUsingDefault: false,
    selectView: jest.fn(),
    ...overrides,
  }
}

beforeEach(() => {
  window.localStorage.clear()
  jest.clearAllMocks()
})

describe("useCaseViewControls.selectAllCases", () => {
  it("restores default filters including 1m createdAfter when already on All cases", () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        ...DEFAULT_CASES_FILTERS,
        createdAfter: { type: "preset", value: null },
      })
    )
    const active = createActiveView({ viewId: null })
    const replaceFilters = jest.fn()

    const { result } = renderHook(() =>
      useCaseViewControls({
        workspaceId: WORKSPACE_ID,
        active,
        cases: {
          filters: {
            ...DEFAULT_CASES_FILTERS,
            createdAfter: { type: "preset", value: null },
          },
          appliedSearchQuery: "",
          search: { query: {}, noMatch: null },
          replaceFilters,
        },
        viewColumns: {
          columns: null,
          visibleColumnIds: [],
          toggleColumn: jest.fn(),
          resetColumns: jest.fn(),
        },
        personalColumns: [],
        viewLayout: {
          layout: null,
          effectiveLayout: "minimal",
          setLayout: jest.fn(),
          resetLayout: jest.fn(),
        },
        personalLayout: "minimal",
      })
    )

    act(() => result.current.selectAllCases())

    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull()
    expect(replaceFilters).toHaveBeenCalledWith(DEFAULT_CASES_FILTERS, {
      resetPagination: true,
    })
    expect(active.selectView).not.toHaveBeenCalled()
  })

  it("clears persisted filters and navigates to All cases when leaving another view", () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        ...DEFAULT_CASES_FILTERS,
        createdAfter: { type: "preset", value: null },
      })
    )
    const active = createActiveView({ viewId: "assigned_to_me" })
    const replaceFilters = jest.fn()

    const { result } = renderHook(() =>
      useCaseViewControls({
        workspaceId: WORKSPACE_ID,
        active,
        cases: {
          filters: DEFAULT_CASES_FILTERS,
          appliedSearchQuery: "",
          search: { query: {}, noMatch: null },
          replaceFilters,
        },
        viewColumns: {
          columns: null,
          visibleColumnIds: [],
          toggleColumn: jest.fn(),
          resetColumns: jest.fn(),
        },
        personalColumns: [],
        viewLayout: {
          layout: null,
          effectiveLayout: "minimal",
          setLayout: jest.fn(),
          resetLayout: jest.fn(),
        },
        personalLayout: "minimal",
      })
    )

    act(() => result.current.selectAllCases())

    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull()
    expect(active.selectView).toHaveBeenCalledWith(null)
    expect(replaceFilters).not.toHaveBeenCalled()
  })
})
