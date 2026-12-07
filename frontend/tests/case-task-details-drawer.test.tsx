import type { ReactElement } from "react"
/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, within } from "@testing-library/react"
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
const mockCheck = jest.fn()
jest.mock("@/hooks/use-response-actions", () => ({
  useRevertResponseActionRun: () => ({ mutate: mockRevert, isPending: false }),
  useCheckResponseActionRun: () => ({
    mutate: mockCheck,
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
  responseAction: ResponseActionRead | null = null,
  rerender?: (ui: ReactElement) => void
) {
  mockUseRuns.mockReturnValue({
    runs,
    isLoading: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: jest.fn(),
  } as unknown as ReturnType<typeof useCaseTaskWorkflowRuns>)
  const drawer = (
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
  if (rerender) {
    rerender(drawer)
    return { rerender }
  }
  return render(drawer)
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
    expect(mockRevert).not.toHaveBeenCalled()
    fireEvent.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: "Revert",
      })
    )

    expect(mockRevert).toHaveBeenCalledWith(
      "wf_abc/exec_123",
      expect.anything()
    )
  })

  it("keeps focus on the run row once a started revert removes its control", () => {
    const { rerender } = renderDrawer([makeRun({ revertible: true })])
    fireEvent.click(screen.getByRole("button", { name: "Revert" }))
    fireEvent.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: "Revert",
      })
    )

    renderDrawer(
      [makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_4" })],
      null,
      rerender
    )

    expect(document.activeElement).toBe(
      screen.getByText("Reverted").closest("[tabindex='-1']")
    )
  })

  it("marks a reverted run and offers no second revert", () => {
    renderDrawer([
      makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_4" }),
      makeRun({
        id: "wf_def/exec_4",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "run-1",
      }),
    ])

    expect(screen.getByText("Reverted")).toBeInTheDocument()
    // The revert is listed under the run it reverts, named by its kind.
    const rows = screen.getAllByRole("listitem")
    expect(rows).toHaveLength(2)
    expect(rows[1]).toHaveTextContent(/^.*Revert · /)
    expect(screen.queryByRole("button", { name: "Revert" })).toBeNull()
  })

  it("lists a revert once when its run was reset", () => {
    renderDrawer([
      makeRun({ run_id: "reset-run", revertible: true }),
      makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_4" }),
      makeRun({
        id: "wf_def/exec_4",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "run-1",
      }),
    ])

    const rows = screen.getAllByRole("listitem")
    expect(rows).toHaveLength(3)
    expect(rows[0]).not.toHaveTextContent(/Revert · /)
    expect(rows[2]).toHaveTextContent(/Revert · /)
  })

  it("keeps a failed revert under its run after a retry", () => {
    renderDrawer([
      makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_5" }),
      makeRun({
        id: "wf_def/exec_5",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "run-1",
      }),
      makeRun({
        id: "wf_def/exec_4",
        status: "FAILED",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "run-1",
      }),
    ])

    const rows = screen.getAllByRole("listitem")
    expect(rows).toHaveLength(3)
    expect(rows[1]).toHaveTextContent(/Revert · /)
    expect(rows[2]).toHaveTextContent(/Revert · failed/i)
  })

  it("keeps earlier attempts under their run when its reset is reverted", () => {
    renderDrawer([
      makeRun({
        run_id: "reset-run",
        revertible: false,
        reverted_by_wf_exec_id: "wf_def/exec_6",
      }),
      makeRun({
        id: "wf_def/exec_6",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "reset-run",
      }),
      makeRun({ revertible: false, reverted_by_wf_exec_id: "wf_def/exec_5" }),
      makeRun({
        id: "wf_def/exec_4",
        status: "FAILED",
        reverts_wf_exec_id: "wf_abc/exec_123",
        reverts_run_id: "run-1",
      }),
    ])

    const rows = screen.getAllByRole("listitem")
    expect(rows).toHaveLength(4)
    expect(rows[1]).toHaveTextContent(/Revert · completed/i)
    expect(rows[2]).not.toHaveTextContent(/Revert · /)
    expect(rows[3]).toHaveTextContent(/Revert · failed/i)
  })

  it("lists the revert target of a revertible response action", () => {
    renderDrawer([], {
      id: "ra-1",
      title: "Isolate endpoint",
      kind: "workflow",
      workflow_alias: "isolate_endpoint",
      revertible: true,
      revert: { workflow_title: "Release endpoint" },
    } as ResponseActionRead)

    expect(screen.getByText("Revertible")).toBeInTheDocument()
    expect(screen.getByText("Release endpoint")).toBeInTheDocument()
    expect(screen.queryByText("Check target")).toBeNull()
    expect(screen.queryByRole("button", { name: "Check" })).toBeNull()
  })

  it("checks a run of a response action that has a check", () => {
    renderDrawer([makeRun({ check: true })], {
      id: "ra-1",
      title: "Isolate endpoint",
      kind: "action",
      action_name: "core.transform.reshape",
      check: { action_name: "core.transform.reshape" },
    } as ResponseActionRead)

    expect(screen.getByText("Check target")).toBeInTheDocument()
    expect(screen.getByText("Non-revertible")).toBeInTheDocument()
    expect(screen.getByRole("listitem")).toHaveTextContent(/Check · /)
    // The whole row is the control, not a nested button.
    const run = screen.getByRole("button", { name: "Run" })
    expect(run).toHaveTextContent("Isolate endpoint")
    const check = screen.getByRole("button", { name: "Check" })
    check.focus()
    fireEvent.click(check)
    expect(mockCheck).not.toHaveBeenCalled()
    fireEvent.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: "Check",
      })
    )

    expect(mockCheck).toHaveBeenCalledWith(
      { responseActionId: "ra-1", caseTaskId: "task-1" },
      expect.anything()
    )
  })
})
