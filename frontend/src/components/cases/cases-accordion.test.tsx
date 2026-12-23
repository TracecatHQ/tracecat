import { fireEvent, render, screen } from "@testing-library/react"
import type { CaseReadMinimal, CaseStatusGroupCounts } from "@/client"
import { CasesAccordion } from "@/components/cases/cases-accordion"

jest.mock("@/components/cases/case-item", () => ({
  CaseItem: () => null,
}))

const NEW_CASE: CaseReadMinimal = {
  id: "00000000-0000-4000-8000-000000000001",
  short_id: "CASE-0001",
  created_at: "2020-01-01T00:00:00Z",
  updated_at: "2020-01-01T00:00:00Z",
  summary: "Synthetic new case",
  status: "new",
  priority: "low",
  severity: "low",
  dropdown_values: [],
  num_sub_cases: 0,
}

const STAGE_COUNTS: CaseStatusGroupCounts = {
  new: 775,
  in_progress: 0,
  on_hold: 0,
  resolved: 0,
  closed: 3,
  other: 0,
  unknown: 0,
}

function renderAccordion(
  props: Partial<Parameters<typeof CasesAccordion>[0]> = {}
) {
  return render(
    <CasesAccordion
      workspaceId="test-workspace"
      cases={[NEW_CASE]}
      selectedId={null}
      selectedCaseIds={new Set()}
      onSelect={jest.fn()}
      onCheckChange={jest.fn()}
      {...props}
    />
  )
}

function renderedGroups(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("[data-status]")).map(
    (element) => element.getAttribute("data-status") ?? ""
  )
}

describe("CasesAccordion", () => {
  it("aligns status-group counts with the trailing list gutter", () => {
    renderAccordion({ stageCounts: STAGE_COUNTS })

    const group = screen.getByRole("button", { name: /^New\b/i })
    expect(group).toHaveClass("pr-4")
    expect(group.querySelector(".ml-auto")).not.toBeNull()
  })

  it("remembers opened and closed groups across remounts per workspace", () => {
    const props = { workspaceId: "test-persistence" }
    const group = () => screen.getByRole("button", { name: /^New\b/i })
    const first = renderAccordion(props)
    expect(group()).toHaveAttribute("aria-expanded", "false")
    fireEvent.click(group())
    expect(group()).toHaveAttribute("aria-expanded", "true")
    first.unmount()

    const otherWorkspace = renderAccordion({ workspaceId: "test-other" })
    expect(group()).toHaveAttribute("aria-expanded", "false")
    otherWorkspace.unmount()

    const reopened = renderAccordion(props)
    expect(group()).toHaveAttribute("aria-expanded", "true")
    fireEvent.click(group())
    reopened.unmount()

    renderAccordion(props)
    expect(group()).toHaveAttribute("aria-expanded", "false")
  })

  it("hides status groups whose count is zero", () => {
    const { container } = renderAccordion({ stageCounts: STAGE_COUNTS })

    expect(renderedGroups(container)).toEqual(["new", "closed"])
    expect(screen.queryByText("In progress")).not.toBeInTheDocument()
  })

  it("keeps a group with loaded cases even when its cached count is zero", () => {
    const { container } = renderAccordion({
      cases: [NEW_CASE, { ...NEW_CASE, id: "moved", status: "in_progress" }],
      stageCounts: STAGE_COUNTS,
    })

    expect(renderedGroups(container)).toEqual(["new", "in_progress", "closed"])
  })

  it("hides empty groups when every case is loaded and counts are unknown", () => {
    const { container } = renderAccordion({ stageCounts: null })

    expect(renderedGroups(container)).toEqual(["new"])
  })

  it("keeps groups visible while more pages or counts may fill them", () => {
    const morePages = renderAccordion({ stageCounts: null, hasNextPage: true })
    expect(renderedGroups(morePages.container)).toHaveLength(7)
    morePages.unmount()

    const countsLoading = renderAccordion({
      stageCounts: null,
      isCountsLoading: true,
    })
    expect(renderedGroups(countsLoading.container)).toHaveLength(7)
  })

  it("renders per-group loading, error, and group-scoped pagination sentinels", () => {
    const fetchClosedNext = jest.fn()
    const observerCallbacks: IntersectionObserverCallback[] = []
    const originalIO = globalThis.IntersectionObserver
    class MockIntersectionObserver implements IntersectionObserver {
      readonly root = null
      readonly rootMargin = ""
      readonly thresholds = []
      constructor(cb: IntersectionObserverCallback) {
        observerCallbacks.push(cb)
      }
      observe = jest.fn()
      unobserve = jest.fn()
      disconnect = jest.fn()
      takeRecords = () => []
    }
    globalThis.IntersectionObserver = MockIntersectionObserver

    try {
      const closedCase: CaseReadMinimal = {
        ...NEW_CASE,
        id: "00000000-0000-4000-8000-000000000099",
        short_id: "CASE-0099",
        status: "closed",
      }
      renderAccordion({
        cases: [closedCase],
        stageCounts: { ...STAGE_COUNTS, new: 5, closed: 200, resolved: 1 },
        expandedGroups: ["new", "closed", "resolved"],
        statusGroupQueries: {
          new: {
            cases: [],
            isLoading: true,
            error: null,
            hasNextPage: false,
            isFetchingNextPage: false,
            fetchNextPage: jest.fn(),
          },
          closed: {
            cases: [closedCase],
            isLoading: false,
            error: null,
            hasNextPage: true,
            isFetchingNextPage: false,
            fetchNextPage: fetchClosedNext,
          },
          resolved: {
            cases: [],
            isLoading: false,
            error: new Error("Query failed"),
            hasNextPage: false,
            isFetchingNextPage: false,
            fetchNextPage: jest.fn(),
          },
        },
      })

      expect(screen.getByText("Loading cases...")).toBeInTheDocument()
      expect(
        screen.getByText(/Failed to load cases: Query failed/)
      ).toBeInTheDocument()
      expect(screen.getByText("Scroll to load more")).toBeInTheDocument()
      expect(observerCallbacks).toHaveLength(1)

      observerCallbacks[0](
        [{ isIntersecting: true } as IntersectionObserverEntry],
        {} as IntersectionObserver
      )
      expect(fetchClosedNext).toHaveBeenCalledTimes(1)
    } finally {
      globalThis.IntersectionObserver = originalIO
    }
  })
})
