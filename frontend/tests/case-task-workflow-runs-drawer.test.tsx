/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { CaseTaskRead, WorkflowRunReadMinimal } from "@/client"
import { CaseTaskWorkflowRunsDrawer } from "@/components/cases/case-task-workflow-runs-drawer"
import { useCaseTaskWorkflowRuns } from "@/hooks/use-workflow-runs"

jest.mock("@/hooks/use-workflow-runs", () => ({
  useCaseTaskWorkflowRuns: jest.fn(),
}))

jest.mock("@/components/cases/case-value-drawer", () => ({
  CaseValueDrawer: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
}))

jest.mock("@/components/executions/nav", () => ({
  WorkflowExecutionStatusIcon: () => null,
}))

const mockUseRuns = useCaseTaskWorkflowRuns as jest.MockedFunction<
  typeof useCaseTaskWorkflowRuns
>

function makeRun(
  overrides: Partial<WorkflowRunReadMinimal>
): WorkflowRunReadMinimal {
  return {
    id: "wf_abc/exec_123",
    run_id: "run-1",
    start_time: "2024-01-01T00:00:00Z",
    status: "COMPLETED",
    workflow_id: "wf_abc",
    workflow_title: "Isolate endpoint",
    ...overrides,
  } as WorkflowRunReadMinimal
}

function renderDrawer(runs: WorkflowRunReadMinimal[], actionTitle?: string) {
  mockUseRuns.mockReturnValue({
    runs,
    isLoading: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: jest.fn(),
  } as unknown as ReturnType<typeof useCaseTaskWorkflowRuns>)
  render(
    <CaseTaskWorkflowRunsDrawer
      task={{ id: "task-1", title: "Contain host" } as CaseTaskRead}
      actionTitle={actionTitle}
      workspaceId="ws-1"
      open
      onOpenChange={jest.fn()}
    />
  )
}

describe("CaseTaskWorkflowRunsDrawer", () => {
  it("links a workflow run to its execution view", () => {
    renderDrawer([makeRun({})])

    expect(
      screen.getByRole("link", { name: /isolate endpoint/i })
    ).toHaveAttribute(
      "href",
      "/workspaces/ws-1/workflows/wf_abc/executions/exec_123"
    )
  })

  it("names an action run after the action and leaves it unlinked", () => {
    renderDrawer(
      [makeRun({ id: "wf_synthetic/exec_9", workflow_title: null })],
      "Reshape"
    )

    expect(screen.getByText("Reshape")).toBeInTheDocument()
    expect(screen.queryByText("Untitled workflow")).not.toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })
})
