import { fireEvent, render, screen } from "@testing-library/react"
import type { CaseReadMinimal } from "@/client"
import { CaseItem } from "@/components/cases/case-item"

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({
    invalidateQueries: jest.fn(),
  }),
}))

const MOCK_CASE: CaseReadMinimal = {
  id: "case-123",
  short_id: "CASE-123",
  summary: "Suspicious login detected",
  status: "closed",
  priority: "high",
  severity: "high",
  verdict: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T01:00:00Z",
  tags: [],
  assignee: null,
  dropdown_values: [],
  num_sub_cases: 0,
  parent: null,
}

describe("CaseItem navigation", () => {
  it.each([undefined, "columns"] as const)(
    "renders a native link in %s layout so middle-click and Ctrl/Cmd-click open in a new tab",
    (layout) => {
      const onClick = jest.fn()
      render(
        <CaseItem
          caseData={MOCK_CASE}
          isSelected={false}
          onClick={onClick}
          layout={layout}
        />
      )

      const link = screen.getByRole("link", {
        name: /Suspicious login detected/,
      })
      expect(link).toHaveAttribute("href", "/workspaces/ws-1/cases/case-123")

      // Modified clicks and middle clicks should let the browser open a new tab
      // without invoking the same-tab selection handler.
      fireEvent.click(link, { ctrlKey: true })
      fireEvent.click(link, { metaKey: true })
      fireEvent.click(link, { shiftKey: true })
      fireEvent.click(link, { button: 1 })
      expect(onClick).not.toHaveBeenCalled()

      // Regular primary click triggers onClick.
      fireEvent.click(link, { button: 0 })
      expect(onClick).toHaveBeenCalledTimes(1)
    }
  )
})
