/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, within } from "@testing-library/react"
import { createRef, type ReactNode } from "react"
import type { CaseListLayout } from "@/client"
import { CaseBadge } from "@/components/cases/case-badge"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CaseItem } from "@/components/cases/case-item"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/timestamps", () => ({
  CreatedAtTimestamp: ({ createdAt }: { createdAt: string }) => (
    <span>{`created ${createdAt}`}</span>
  ),
  UpdatedAtTimestamp: ({ updatedAt }: { updatedAt: string }) => (
    <span>{`updated ${updatedAt}`}</span>
  ),
  RowTimestamps: ({
    createdAt,
    updatedAt,
  }: {
    createdAt: string
    updatedAt: string
  }) => (
    <>
      <span>{`created ${createdAt}`}</span>
      <span>{`updated ${updatedAt}`}</span>
    </>
  ),
}))

jest.mock("@/components/ui/tooltip", () => ({
  TooltipProvider: ({ children }: { children: ReactNode }) => children,
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => children,
  TooltipContent: ({ children }: { children: ReactNode }) => (
    <div role="tooltip">{children}</div>
  ),
}))

function renderCaseItem(
  searchMatch?: NonNullable<import("@/client").CaseReadMinimal["search_match"]>,
  layout: CaseListLayout = "minimal"
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })

  return render(
    <QueryClientProvider client={queryClient}>
      <CaseItem
        layout={layout}
        caseData={{
          id: "case-1",
          search_match: searchMatch,
          short_id: "CASE-0001",
          num_sub_cases: 0,
          created_at: "2026-04-13T00:00:00Z",
          updated_at: "2026-04-13T00:01:30Z",
          summary: "Database alert",
          status: "new",
          priority: "medium",
          severity: "high",
          tags: [{ id: "tag-1", ref: "prod", name: "prod", color: null }],
          dropdown_values: [
            {
              id: "dropdown-value-1",
              definition_id: "dropdown-definition-1",
              definition_ref: "analyst_verdict",
              definition_name: "Analyst verdict",
              option_id: "dropdown-option-1",
              option_label: "Benign",
              option_ref: "benign",
              option_icon_name: null,
              option_color: null,
            },
          ],
          durations: [
            {
              id: "duration-value-1",
              definition_id: "duration-1",
              case_id: "case-1",
              started_at: "2026-04-13T00:00:00Z",
              ended_at: "2026-04-13T00:01:30Z",
              duration: "P1DT4H4M10.01724S",
            },
          ],
          field_values: {
            priority_reason: "Customer impact",
          },
        }}
        isSelected={false}
        onClick={jest.fn()}
        visibleColumnIds={[
          "dropdown:analyst_verdict",
          "field:priority_reason",
          "duration:duration-1",
        ]}
        fieldMetadataById={
          new Map([
            [
              "priority_reason",
              { display_name: "Why this matters", type: "TEXT" },
            ],
          ])
        }
        durationNamesById={new Map([["duration-1", "Time to resolve"]])}
      />
    </QueryClientProvider>
  )
}

describe("CaseItem", () => {
  it("renders lexical excerpts as text and never executes source markup", () => {
    const source =
      '<img src=x onerror="alert(1)"> PowerShell <script>alert(2)</script>'
    const { container } = renderCaseItem({
      score: 2000000,
      matched_columns: ["description"],
      excerpts: [source],
    })
    expect(screen.getByText("Matched description")).toBeInTheDocument()
    expect(container).toHaveTextContent(source)
    expect(container.querySelector("script")).toBeNull()
    expect(container.querySelector('img[src="x"]')).toBeNull()
  })

  it("renders durations after tags and before timestamps, with tooltip labels", () => {
    const { container } = renderCaseItem()

    const tag = screen.getByText("prod")
    const [duration] = screen.getAllByText("Time to resolve")
    const createdAt = screen.getByText("created 2026-04-13T00:00:00Z")
    const customFieldValue = screen.getByText("Customer impact")
    const customFieldBadge = customFieldValue.closest("div.inline-flex")
    const durationBadge = duration.closest("div.inline-flex")

    expect(customFieldBadge).not.toBeNull()
    expect(durationBadge).not.toBeNull()

    expect(
      tag.compareDocumentPosition(duration) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy()
    expect(
      duration.compareDocumentPosition(createdAt) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy()
    expect(container).toHaveTextContent("Time to resolve: 1d")
    expect(screen.getAllByText("Time to resolve")).toHaveLength(2)
    expect(
      screen.getByText("Duration: 1 day, 4 hours, 4 minutes, 10 seconds")
    ).toBeInTheDocument()
    expect(screen.getByText(/Started:/)).toBeInTheDocument()
    expect(screen.getByText(/Ended:/)).toBeInTheDocument()
    expect(screen.getByText("Analyst verdict")).toBeInTheDocument()
    expect(screen.getByText("Why this matters")).toBeInTheDocument()
  })

  it("adds Priority and Severity hover tooltips in minimal layout only", () => {
    const minimal = renderCaseItem(undefined, "minimal")
    const minimalTooltips = within(minimal.container)
      .getAllByRole("tooltip")
      .map((node) => node.textContent)
    expect(minimalTooltips).toContain("Priority")
    expect(minimalTooltips).toContain("Severity")
    minimal.unmount()

    const columns = renderCaseItem(undefined, "columns")
    const columnTooltips = within(columns.container)
      .getAllByRole("tooltip")
      .map((node) => node.textContent)
    expect(columnTooltips).not.toContain("Priority")
    expect(columnTooltips).not.toContain("Severity")
  })

  it("forwards ref and DOM event handlers through CaseBadge for TooltipTrigger(asChild)", () => {
    const ref = createRef<HTMLDivElement>()
    const onMouseEnter = jest.fn()
    render(
      <CaseBadge ref={ref} {...PRIORITIES.medium} onMouseEnter={onMouseEnter} />
    )

    expect(ref.current).toBeInstanceOf(HTMLDivElement)
    fireEvent.mouseEnter(screen.getByText("Medium"))
    expect(onMouseEnter).toHaveBeenCalledTimes(1)
  })
})
