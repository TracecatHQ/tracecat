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

const mockHasEntitlement = jest.fn()
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: mockHasEntitlement }),
}))

const mockUseExecution = jest.fn()
jest.mock("@/lib/hooks", () => ({
  useCompactWorkflowExecution: (id?: string, options?: { runId?: string }) =>
    mockUseExecution(id, options?.runId),
}))

jest.mock("@/components/json-viewer", () => ({
  JsonViewWithControls: ({ src }: { src: unknown }) => (
    <pre>{JSON.stringify(src)}</pre>
  ),
}))

jest.mock("@/components/executions/collection-object-result", () => ({
  CollectionObjectResult: () => <div>Stored collection</div>,
}))

jest.mock("@/components/executions/external-object-result", () => ({
  ExternalObjectResult: () => <div>Stored result</div>,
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
          case_id: "case-1",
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

function mockExecution(
  events: Record<string, unknown>[],
  status = "COMPLETED"
) {
  mockUseExecution.mockReturnValue({
    execution: { status, events },
    executionIsLoading: false,
    executionError: null,
  })
}

describe("CaseTaskDetailsDrawer", () => {
  beforeEach(() => {
    mockHasEntitlement.mockReturnValue(true)
    mockUseExecution.mockReset()
    mockCheck.mockReset()
    mockRevert.mockReset()
  })

  it("links a workflow run to its execution view", () => {
    renderDrawer([makeRun({})])

    expect(
      screen.getByRole("link", { name: "Open run: Isolate endpoint" })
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

  it("opens a workflow run in the drawer and goes back to the task", () => {
    mockExecution([
      { action_ref: "__workflow_trigger__", action_input: { host_id: "h-1" } },
      { action_ref: "isolate", action_result: { ignored: true } },
      {
        action_ref: "__workflow_completed__",
        source_event_id: 9,
        action_result: { isolated: true },
      },
    ])
    renderDrawer([makeRun({})])

    expect(mockUseExecution).not.toHaveBeenCalled()
    fireEvent.click(
      screen.getByRole("button", { name: "View results: Isolate endpoint" })
    )

    expect(mockUseExecution).toHaveBeenCalledWith("wf_abc/exec_123", "run-1")
    expect(screen.getByText("Inputs")).toBeInTheDocument()
    expect(screen.getByText('{"host_id":"h-1"}')).toBeInTheDocument()
    expect(screen.getByText("Result")).toBeInTheDocument()
    expect(screen.getByText('{"isolated":true}')).toBeInTheDocument()
    expect(screen.queryByText("Error")).toBeNull()
    expect(
      screen.getByRole("heading", { name: "Isolate endpoint" })
    ).toBeInTheDocument()
    expect(screen.getByRole("link", { name: /open run/i })).toHaveAttribute(
      "href",
      "/workspaces/ws-1/workflows/wf_abc/executions/exec_123"
    )
    // The task is out of the way, and keyboard focus is on the way back
    expect(screen.queryByRole("button", { name: /view results/i })).toBeNull()
    const back = screen.getByRole("button", { name: "Back to task" })
    expect(back).toHaveFocus()

    fireEvent.click(back)
    expect(screen.queryByText("Result")).toBeNull()
    expect(
      screen.getByRole("button", { name: "View results: Isolate endpoint" })
    ).toHaveFocus()
  })

  it("reads each attempt of a reset run by its own run ID", () => {
    mockUseExecution.mockImplementation((_id?: string, runId?: string) => ({
      execution: {
        status: "COMPLETED",
        events: [
          {
            action_ref: "__workflow_completed__",
            source_event_id: 9,
            action_result: { attempt: runId },
          },
        ],
      },
      executionIsLoading: false,
      executionError: null,
    }))
    renderDrawer([
      makeRun({ run_id: "run-2", workflow_title: "Second attempt" }),
      makeRun({
        run_id: "run-1",
        status: "TERMINATED",
        workflow_title: "First attempt",
      }),
    ])

    fireEvent.click(
      screen.getByRole("button", { name: "View results: First attempt" })
    )
    expect(mockUseExecution).toHaveBeenLastCalledWith(
      "wf_abc/exec_123",
      "run-1"
    )
    expect(screen.getByText('{"attempt":"run-1"}')).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Back to task" }))
    fireEvent.click(
      screen.getByRole("button", { name: "View results: Second attempt" })
    )
    expect(mockUseExecution).toHaveBeenLastCalledWith(
      "wf_abc/exec_123",
      "run-2"
    )
    expect(screen.getByText('{"attempt":"run-2"}')).toBeInTheDocument()
  })

  it("shows the error of a failed action run and no result", () => {
    mockExecution(
      [
        {
          action_ref: "__workflow_trigger__",
          action_input: { host_id: "h-1" },
        },
        {
          action_ref: "reshape",
          action_error: { message: "step failed" },
        },
        {
          action_ref: "__workflow_failure__",
          action_error: {
            message: "Workflow failed",
            root_cause_message: "Host not found",
          },
        },
      ],
      "FAILED"
    )
    renderDrawer([
      makeRun({
        id: "wf_synthetic/exec_9",
        status: "FAILED",
        workflow_id: null,
        workflow_title: "Reshape",
      }),
    ])

    fireEvent.click(
      screen.getByRole("button", { name: "View results: Reshape" })
    )

    expect(screen.getByText("Error")).toBeInTheDocument()
    expect(screen.getByText("Host not found")).toBeInTheDocument()
    expect(screen.queryByText("Result")).toBeNull()
  })

  it("says a run that has not returned is still running", () => {
    mockExecution(
      [{ action_ref: "__workflow_trigger__", action_input: null }],
      "RUNNING"
    )
    renderDrawer([makeRun({ status: "RUNNING" })])

    fireEvent.click(
      screen.getByRole("button", { name: "View results: Isolate endpoint" })
    )

    expect(screen.getByText("No inputs")).toBeInTheDocument()
    expect(screen.getByText("Still running")).toBeInTheDocument()
  })

  it("reads a result kept in object storage by its event", () => {
    mockExecution([
      {
        action_ref: "__workflow_completed__",
        source_event_id: 9,
        action_result: {
          type: "external",
          ref: {
            bucket: "b",
            key: "k",
            size_bytes: 1,
            sha256: "s",
            backend: "s3",
          },
        },
      },
    ])
    renderDrawer([makeRun({})])

    fireEvent.click(
      screen.getByRole("button", { name: "View results: Isolate endpoint" })
    )

    expect(screen.getByText("Stored result")).toBeInTheDocument()
  })

  it("links an agent run to its session in the case", () => {
    renderDrawer([
      makeRun({
        id: "wf_synthetic/exec_9",
        status: "RUNNING",
        workflow_id: null,
        workflow_title: null,
        agent_name: "RDS operator",
        agent_preset_id: "preset-1",
        agent_session_id: "session-1",
        awaiting_approval: true,
      }),
    ])

    expect(
      screen.getByRole("link", { name: "Open session: RDS operator" })
    ).toHaveAttribute(
      "href",
      "/workspaces/ws-1/cases/case-1?tab=agent-sessions&session=session-1"
    )
    expect(screen.getByRole("listitem")).toHaveTextContent(/Awaiting approval/)
    expect(screen.queryByRole("button", { name: /results/i })).toBeNull()
    expect(screen.queryByRole("link", { name: /open run/i })).toBeNull()
  })

  it("lists the prompt and targets of an agent response action", () => {
    renderDrawer([], {
      id: "ra-1",
      title: "Delete database",
      kind: "agent",
      agent: "rds-operator",
      prompt: "Delete ${{ TRIGGER.db_instance_id }}.",
      revertible: true,
      revert: { agent: "rds-operator", agent_name: "RDS operator" },
    } as ResponseActionRead)

    expect(screen.getByText("Prompt")).toBeInTheDocument()
    expect(
      screen.getByText("Delete ${{ TRIGGER.db_instance_id }}.")
    ).toBeInTheDocument()
    expect(screen.getByText("RDS operator")).toBeInTheDocument()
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

  it("offers both a check and a revert on a finished run", () => {
    renderDrawer([
      makeRun({
        revertible: true,
        checkable: true,
        response_action_id: "ra-1",
      }),
      // A run that cannot be checked: still running, or itself a check
      makeRun({ id: "wf_abc/exec_2", status: "RUNNING" }),
      makeRun({ id: "wf_abc/exec_3", check: true, response_action_id: "ra-1" }),
    ])

    expect(screen.getByRole("button", { name: "Revert" })).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Check run" }))
    expect(mockCheck).not.toHaveBeenCalled()
    const dialog = screen.getByRole("alertdialog")
    expect(dialog).toHaveTextContent("Check this run?")
    fireEvent.click(within(dialog).getByRole("button", { name: "Check" }))

    // The check is of the run, not of the inputs the task would start one with
    expect(mockCheck).toHaveBeenCalledWith(
      { responseActionId: "ra-1", wfExecId: "wf_abc/exec_123" },
      expect.anything()
    )
    expect(mockRevert).not.toHaveBeenCalled()
  })

  it("offers no check on a run whose response action has none", () => {
    renderDrawer([makeRun({ revertible: true, response_action_id: "ra-1" })])

    expect(screen.getByRole("button", { name: "Revert" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Check run" })).toBeNull()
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
