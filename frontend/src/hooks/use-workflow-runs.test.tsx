import { renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { workflowExecutionsSearchWorkflowExecutions } from "@/client"
import { useWorkflowRuns } from "@/hooks/use-workflow-runs"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  workflowExecutionsSearchWorkflowExecutions: jest.fn(),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws",
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      {children}
    </QueryClientProvider>
  )
}

describe("useWorkflowRuns", () => {
  beforeEach(() => {
    jest
      .mocked(workflowExecutionsSearchWorkflowExecutions)
      .mockReset()
      .mockResolvedValue({ items: [], has_more: false } as never)
  })

  it.each([
    [undefined, false],
    [true, true],
  ])("searches with fromCaseTask %s as %s", async (fromCaseTask, expected) => {
    renderHook(() => useWorkflowRuns({ fromCaseTask }), { wrapper })

    await waitFor(() =>
      expect(workflowExecutionsSearchWorkflowExecutions).toHaveBeenCalledWith(
        expect.objectContaining({ workspaceId: "ws", fromCaseTask: expected })
      )
    )
  })
})
