/**
 * @jest-environment jsdom
 */

import { act, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseReadMinimal } from "@/client"
import { CaseRelatedCasesList } from "@/components/cases/case-related-cases-list"
import { useLinkedCases } from "@/hooks/use-linked-cases"
import { useMediaQuery } from "@/hooks/use-media-query"

jest.mock("@/hooks/use-linked-cases", () => ({
  useLinkedCases: jest.fn(),
}))

jest.mock("@/hooks/use-media-query", () => ({
  useMediaQuery: jest.fn(),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: () => false }),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({ members: [] }),
}))

jest.mock("@/lib/hooks", () => ({
  useCaseDropdownDefinitions: () => ({ dropdownDefinitions: [] }),
  useCaseTagCatalog: () => ({ caseTags: [] }),
  useGetCase: () => ({
    caseData: { fields: [] },
    caseDataIsLoading: false,
    caseDataError: null,
  }),
}))

const relatedCase = {
  id: "case-2",
  short_id: "CASE-0002",
  summary: "Unexpected administrator login",
  status: "in_progress",
  priority: "high",
  severity: "critical",
  assignee: null,
  tags: [],
  dropdown_values: [],
  num_tasks_completed: 0,
  num_tasks_total: 0,
  created_at: "2026-10-07T00:00:00Z",
  updated_at: "2026-10-07T00:00:00Z",
} as unknown as CaseReadMinimal

function renderList() {
  return render(
    <CaseRelatedCasesList
      tableId="table-1"
      rowId="row-1"
      caseId="case-1"
      workspaceId="ws-1"
    />
  )
}

describe("CaseRelatedCasesList", () => {
  beforeEach(() => {
    jest.mocked(useLinkedCases).mockReturnValue({
      linkedCases: [relatedCase],
      linkedCasesIsLoading: false,
      linkedCasesError: null,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: jest.fn(),
    } as unknown as ReturnType<typeof useLinkedCases>)
    jest.spyOn(window, "open").mockImplementation(() => null)
    jest.mocked(useMediaQuery).mockReturnValue(true)
    // jsdom lays everything out at 0x0, which the card's hideWhenDetached
    // reads as a row scrolled out of view.
    jest
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockReturnValue(
        DOMRect.fromRect({ x: 16, y: 16, width: 320, height: 36 })
      )
    jest
      .spyOn(document.documentElement, "clientWidth", "get")
      .mockReturnValue(1280)
    jest
      .spyOn(document.documentElement, "clientHeight", "get")
      .mockReturnValue(800)
  })

  afterEach(() => {
    jest.restoreAllMocks()
  })

  it("lists the other cases as rows with ID, title, status and priority", () => {
    renderList()

    const row = screen.getByRole("button", {
      name: /CASE-0002\s*Unexpected administrator login/,
    })
    expect(row).toBeVisible()
    expect(row).toHaveTextContent("In Progress")
    expect(row).toHaveTextContent("High")
    expect(jest.mocked(useLinkedCases)).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      tableId: "table-1",
      rowId: "row-1",
      excludeCaseId: "case-1",
    })
  })

  it("loads every page of related cases instead of offering Load more", () => {
    const fetchNextPage = jest.fn()
    jest.mocked(useLinkedCases).mockReturnValue({
      linkedCases: [relatedCase],
      linkedCasesIsLoading: false,
      linkedCasesError: null,
      hasNextPage: true,
      isFetchingNextPage: false,
      fetchNextPage,
    } as unknown as ReturnType<typeof useLinkedCases>)
    renderList()

    expect(fetchNextPage).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull()
  })

  it("stops paging when a page fails to load", () => {
    const fetchNextPage = jest.fn()
    jest.mocked(useLinkedCases).mockReturnValue({
      linkedCases: [relatedCase],
      linkedCasesIsLoading: false,
      linkedCasesError: new Error("failed"),
      hasNextPage: true,
      isFetchingNextPage: false,
      fetchNextPage,
    } as unknown as ReturnType<typeof useLinkedCases>)
    renderList()

    expect(fetchNextPage).not.toHaveBeenCalled()
    expect(screen.getByText("Failed to load related cases.")).toBeVisible()
  })

  it("pins a case's card on click, with a link that opens it in a new tab", async () => {
    const user = userEvent.setup()
    renderList()

    await user.click(screen.getByText("Unexpected administrator login"))

    const link = await screen.findByRole("link", { name: /Open case/ })
    expect(link).toHaveAttribute("href", "/workspaces/ws-1/cases/case-2")
    expect(link).toHaveAttribute("target", "_blank")
    expect(window.open).not.toHaveBeenCalled()

    await user.keyboard("{Escape}")
    expect(screen.queryByRole("link", { name: /Open case/ })).toBeNull()
  })

  it("opens the case in a new tab on Ctrl-click instead of pinning", async () => {
    const user = userEvent.setup()
    renderList()

    await user.keyboard("{Control>}")
    await user.click(screen.getByText("Unexpected administrator login"))
    await user.keyboard("{/Control}")

    expect(window.open).toHaveBeenCalledWith(
      "/workspaces/ws-1/cases/case-2",
      "_blank",
      "noopener,noreferrer"
    )
    expect(screen.queryByRole("link", { name: /Open case/ })).toBeNull()
    // A focused row would reopen its card when the tab comes back.
    expect(
      screen.getByText("Unexpected administrator login").closest("button")
    ).not.toHaveFocus()
  })

  it("keeps a pinned card when another case is Ctrl-clicked", async () => {
    jest.mocked(useLinkedCases).mockReturnValue({
      linkedCases: [
        relatedCase,
        {
          ...relatedCase,
          id: "case-3",
          short_id: "CASE-0003",
          summary: "Outbound connection to blocked domain",
        },
      ],
      linkedCasesIsLoading: false,
      linkedCasesError: null,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: jest.fn(),
    } as unknown as ReturnType<typeof useLinkedCases>)
    const user = userEvent.setup()
    renderList()

    await user.click(screen.getByText("Unexpected administrator login"))
    await user.keyboard("{Control>}")
    await user.click(screen.getByText("Outbound connection to blocked domain"))
    await user.keyboard("{/Control}")
    await user.unhover(
      screen.getByText("Outbound connection to blocked domain")
    )

    expect(window.open).toHaveBeenCalledWith(
      "/workspaces/ws-1/cases/case-3",
      "_blank",
      "noopener,noreferrer"
    )
    expect(screen.getByRole("link", { name: /Open case/ })).toHaveAttribute(
      "href",
      "/workspaces/ws-1/cases/case-2"
    )
  })

  it("drops a hovered card when the window loses focus", async () => {
    const user = userEvent.setup()
    renderList()

    await user.hover(screen.getByText("Unexpected administrator login"))
    expect(
      await screen.findByRole("link", { name: /Open case/ })
    ).toBeInTheDocument()

    act(() => {
      window.dispatchEvent(new Event("blur"))
    })
    expect(screen.queryByRole("link", { name: /Open case/ })).toBeNull()
  })
})
