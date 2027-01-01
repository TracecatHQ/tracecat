import { render, screen, within } from "@testing-library/react"
import type { KnowledgeEntryRead, ToolCallRead } from "@/client"
import { TriageKnowledgeResults } from "@/components/cases/triage-knowledge-results"
import { useCaseTriageToolCall } from "@/hooks/use-case-triage"
import { useKnowledgeEntry } from "@/hooks/use-knowledge"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriageToolCall: jest.fn(),
}))
jest.mock("@/hooks/use-knowledge", () => ({ useKnowledgeEntry: jest.fn() }))

const KNOWN = {
  id: "entry-1",
  title: "Authorized edge scanner",
  kind: "fact",
  signal: "expected",
  icon: null,
  icon_color: null,
  updated_at: "2026-12-02T00:00:00Z",
} as KnowledgeEntryRead

function renderResult(result: unknown) {
  jest.mocked(useCaseTriageToolCall).mockReturnValue({
    toolCall: { result },
    toolCallIsLoading: false,
    toolCallError: null,
  } as ReturnType<typeof useCaseTriageToolCall>)
  jest.mocked(useKnowledgeEntry).mockImplementation(({ entryId }) => ({
    entry: entryId === KNOWN.id ? KNOWN : undefined,
    entryIsLoading: false,
    entryError: null,
  }))
  render(
    <TriageKnowledgeResults
      caseId="case-1"
      workspaceId="workspace-1"
      call={{ id: "call-1" } as ToolCallRead}
    />
  )
}

describe("TriageKnowledgeResults", () => {
  it("links each entry with why it matched, and keeps a deleted one", () => {
    renderResult({
      count: 2,
      shown: [
        {
          id: "entry-1",
          updated_at: "2026-12-01T00:00:00Z",
          matched_on: ["203.0.113.10", "scanner"],
        },
        {
          id: "entry-gone",
          updated_at: "2026-12-01T00:00:00Z",
          matched_on: ["T1059"],
        },
      ],
    })

    const [known, gone] = screen.getAllByRole("listitem")
    expect(
      within(known).getByRole("link", { name: "Authorized edge scanner" })
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/cases/knowledge?entry=entry-1"
    )
    expect(known).toHaveTextContent("matched on 203.0.113.10, scanner")
    expect(known).toHaveTextContent("edited since this run")
    expect(gone).toHaveTextContent("An entry that is no longer available")
    expect(gone).toHaveTextContent("matched on T1059")
  })

  it("says so when nothing matched or the result has another shape", () => {
    renderResult({ count: 0, shown: [] })
    expect(screen.getByText("No entries matched")).toBeInTheDocument()

    renderResult("cut off")
    expect(screen.getByText(/could not be loaded/)).toBeInTheDocument()
  })
})
