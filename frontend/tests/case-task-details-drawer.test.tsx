/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import type {
  CaseTaskRead,
  ResponseActionRead,
  WorkflowRunReadMinimal,
} from "@/client"
import { CaseTaskDetailsDrawer } from "@/components/cases/case-task-details-drawer"
import { useCaseTaskWorkflowRuns } from "@/hooks/use-workflow-runs"

jest.mock("@/hooks/use-workflow-runs", () => ({
  useCaseTaskWorkflowRuns: jest.fn(),
}))

const mockRevert = jest.fn()
const mockPreview = jest.fn()
jest.mock("@/hooks/use-response-actions", () => ({
  useRevertResponseActionRun: () => ({ mutate: mockRevert, isPending: false }),
  usePreviewResponseActionRun: () => ({
    mutate: mockPreview,
    isPending: false,
  }),
}))

jest.mock("@/components/cases/case-value-drawer", () => ({
  CaseValueDrawer: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
}))

jest.mock("@/components/cases/case-description-editor", () => ({
  CaseCommentViewer: ({ content }: { content: string }) => <div>{content}</div>,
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

function renderDrawer(
  runs: WorkflowRunReadMinimal[],
  responseAction: ResponseActionRead | null = null
) {
  mockUseRuns.mockReturnValue({
    runs,
    isLoading: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: jest.fn(),
  } as unknown as ReturnType<typeof useCaseTaskWorkflowRuns>)
  render(
    <CaseTaskDetailsDrawer
      task={
        {
          id: "task-1",
          title: "Contain host",
          description: null,
          created_at: "2024-01-01T00:00:00Z",
          updated_at: "2024-01-01T00:00:00Z",
        } as CaseTaskRead
      }
      status="todo"
      priority="unknown"
      assignee={null}
      responseAction={responseAction}
      onRun={jest.fn()}
      runPending={false}
      workspaceId="ws-1"
      open
      onOpenChange={jest.fn()}
    />
  )
}

describe("CaseTaskDetailsDrawer", () => {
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
    renderDrawer([
      makeRun({
        id: "wf_synthetic/exec_9",
        workflow_id: null,
        workflow_title: "Reshape",
      }),
    ])

    expect(screen.getByText("Reshape")).toBeInTheDocument()
    expect(screen.queryByText("Untitled workflow")).not.toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })

  it("reverts a revertible run", () => {
    renderDrawer([makeRun({ revertible: true })])

    fireEvent.click(screen.getByRole("button", { name: "Revert" }))

    expect(mockRevert).toHaveBeenCalledWith(
      "wf_abc/exec_123",
      expect.anything()
    )
  })

  it("marks a reverted run and offers no second revert", () => {
    renderDrawer([
      makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_4" }),
      makeRun({ id: "wf_def/exec_4", reverts_wf_exec_id: "wf_abc/exec_123" }),
    ])

    expect(screen.getByText("Reverted")).toBeInTheDocument()
    expect(screen.getByText("Revert")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Revert" })).toBeNull()
  })

  it("previews a run of a response action that has a preview", () => {
    renderDrawer([makeRun({ preview: true })], {
      id: "ra-1",
      title: "Isolate endpoint",
      kind: "action",
      action_name: "core.transform.reshape",
      preview: { action_name: "core.transform.reshape" },
    } as ResponseActionRead)

    expect(screen.getByText("Preview", { selector: "div" })).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))

    expect(mockPreview).toHaveBeenCalledWith(
      { responseActionId: "ra-1", caseTaskId: "task-1" },
      expect.anything()
    )
  })
})
