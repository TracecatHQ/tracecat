/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseRead, CaseTaskRead } from "@/client"
import { CasePanelTasksGroup } from "@/components/cases/case-panel-tasks-group"
import { getCaseTaskProgress } from "@/components/cases/case-task-status"
import { useAllResponseActions } from "@/hooks/use-response-actions"
import { useUpdateCaseTask } from "@/lib/hooks"

const mockUpdateTask = jest.fn()

jest.mock("@/lib/hooks", () => ({
  useUpdateCaseTask: jest.fn(),
}))

jest.mock("@/hooks/use-response-actions", () => ({
  useAllResponseActions: jest.fn(),
  useRunResponseAction: () => ({ mutate: jest.fn(), isPending: false }),
}))

jest.mock("@/components/cases/case-task-details-drawer", () => ({
  CaseTaskDetailsDrawer: ({
    open,
    task,
    status,
  }: {
    open: boolean
    task: CaseTaskRead
    status: string
  }) =>
    open ? (
      <div data-testid="task-details-drawer">
        {task.title} ({status})
      </div>
    ) : null,
}))

jest.mock("@/components/cases/workflow-trigger-dialog", () => ({
  WorkflowTriggerDialog: () => null,
}))

const mockUseUpdateCaseTask = useUpdateCaseTask as jest.MockedFunction<
  typeof useUpdateCaseTask
>
const mockUseAllResponseActions = useAllResponseActions as jest.MockedFunction<
  typeof useAllResponseActions
>

const caseData = { id: "case-1" } as unknown as CaseRead

function makeTask(overrides: Partial<CaseTaskRead> = {}): CaseTaskRead {
  return {
    id: "task-1",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    case_id: "case-1",
    title: "Isolate host",
    description: null,
    status: "todo",
    priority: "medium",
    assignee: null,
    workflow_id: null,
    response_action_id: null,
    default_trigger_values: null,
    ...overrides,
  }
}

describe("CasePanelTasksGroup", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockUseUpdateCaseTask.mockReturnValue({
      updateTask: mockUpdateTask,
    } as unknown as ReturnType<typeof useUpdateCaseTask>)
    mockUseAllResponseActions.mockReturnValue({
      responseActions: [],
      isLoading: false,
      error: null,
    })
  })

  it("renders Add task when empty and navigates to the Tasks tab on click", () => {
    const onOpenTasksTab = jest.fn()
    render(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={[]}
        isLoading={false}
        taskProgress={{ done: 0, total: 0 }}
        onOpenTasksTab={onOpenTasksTab}
      />
    )

    fireEvent.click(screen.getByRole("button", { name: "Add task" }))
    expect(onOpenTasksTab).toHaveBeenCalledTimes(1)
  })

  it("orders tasks by urgency, shows done/total progress, and caps at 5 rows", () => {
    const tasks: CaseTaskRead[] = [
      makeTask({ id: "t-done", title: "Done task", status: "completed" }),
      makeTask({
        id: "t-crit",
        title: "Critical task",
        status: "todo",
        priority: "critical",
      }),
      makeTask({ id: "t-2", title: "Task 2", status: "todo", priority: "low" }),
      makeTask({ id: "t-3", title: "Task 3", status: "todo", priority: "low" }),
      makeTask({ id: "t-4", title: "Task 4", status: "todo", priority: "low" }),
      makeTask({ id: "t-5", title: "Task 5", status: "todo", priority: "low" }),
    ]
    const onOpenTasksTab = jest.fn()
    render(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={tasks}
        isLoading={false}
        taskProgress={getCaseTaskProgress(tasks)}
        onOpenTasksTab={onOpenTasksTab}
      />
    )

    // Progress header opens the Tasks tab
    const progressButton = screen.getByRole("button", {
      name: "Open tasks tab (1 of 6 done)",
    })
    expect(progressButton).toHaveTextContent("1/6")
    fireEvent.click(progressButton)
    expect(onOpenTasksTab).toHaveBeenCalledTimes(1)

    // Critical open task is first; completed task is 6th (hidden under cap)
    expect(screen.getByText("Critical task")).toBeInTheDocument()
    expect(screen.queryByText("Done task")).toBeNull()

    // Show 1 more reveals the hidden completed task
    fireEvent.click(screen.getByRole("button", { name: "Show 1 more" }))
    expect(screen.getByText("Done task")).toBeInTheDocument()

    // Response actions query does not fire until a task drawer is opened
    expect(mockUseAllResponseActions).not.toHaveBeenCalled()
  })

  it("updates task status inline and opens the task details drawer on title click", async () => {
    const user = userEvent.setup()
    const tasks = [makeTask({ id: "task-1", title: "Revoke tokens" })]

    render(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={tasks}
        isLoading={false}
        taskProgress={getCaseTaskProgress(tasks)}
        onOpenTasksTab={jest.fn()}
      />
    )

    // Progress starts at 0/1 and updates optimistically on inline completion
    expect(
      screen.getByRole("button", { name: "Open tasks tab (0 of 1 done)" })
    ).toHaveTextContent("0/1")

    // Change status via the inline status menu
    await user.click(
      screen.getByRole("button", { name: "Change status: To do" })
    )
    await user.click(await screen.findByRole("menuitem", { name: "Completed" }))
    expect(mockUpdateTask).toHaveBeenCalledWith(
      { status: "completed" },
      expect.objectContaining({ onError: expect.any(Function) })
    )
    expect(
      screen.getByRole("button", { name: "Open tasks tab (1 of 1 done)" })
    ).toHaveTextContent("1/1")

    // Clicking the title opens the details drawer with the optimistic status
    await user.click(
      screen.getByRole("button", { name: "View task details: Revoke tokens" })
    )
    expect(screen.getByTestId("task-details-drawer")).toHaveTextContent(
      "Revoke tokens (completed)"
    )
    expect(mockUseAllResponseActions).toHaveBeenCalledWith("ws-1", true)
  })

  it("clears optimistic status even when completion pushes a task out of the top 5", async () => {
    const user = userEvent.setup()
    const initialTasks = [
      makeTask({
        id: "t-1",
        title: "Top task",
        status: "todo",
        priority: "critical",
      }),
      makeTask({ id: "t-2", title: "Task 2", status: "todo", priority: "low" }),
      makeTask({ id: "t-3", title: "Task 3", status: "todo", priority: "low" }),
      makeTask({ id: "t-4", title: "Task 4", status: "todo", priority: "low" }),
      makeTask({ id: "t-5", title: "Task 5", status: "todo", priority: "low" }),
      makeTask({ id: "t-6", title: "Task 6", status: "todo", priority: "low" }),
    ]

    const { rerender } = render(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={initialTasks}
        isLoading={false}
        taskProgress={getCaseTaskProgress(initialTasks)}
        onOpenTasksTab={jest.fn()}
      />
    )

    // Complete the top task inline
    const statusButtons = screen.getAllByRole("button", {
      name: "Change status: To do",
    })
    await user.click(statusButtons[0])
    await user.click(await screen.findByRole("menuitem", { name: "Completed" }))
    expect(mockUpdateTask).toHaveBeenCalledTimes(1)

    // Server confirms completion; Top task is pushed to 6th and unmounts
    const completedTasks = initialTasks.map((task) =>
      task.id === "t-1" ? { ...task, status: "completed" as const } : task
    )
    rerender(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={completedTasks}
        isLoading={false}
        taskProgress={getCaseTaskProgress(completedTasks)}
        onOpenTasksTab={jest.fn()}
      />
    )
    expect(screen.queryByText("Top task")).toBeNull()

    // Someone reopens Top task; it returns to the top 5 and must not stay stuck on Completed
    rerender(
      <CasePanelTasksGroup
        caseId="case-1"
        workspaceId="ws-1"
        caseData={caseData}
        tasks={initialTasks}
        isLoading={false}
        taskProgress={getCaseTaskProgress(initialTasks)}
        onOpenTasksTab={jest.fn()}
      />
    )
    expect(screen.getByText("Top task")).toBeInTheDocument()
    const reopenedStatusButtons = screen.getAllByRole("button", {
      name: "Change status: To do",
    })
    expect(reopenedStatusButtons).toHaveLength(5)

    // Completing Top task again triggers updateTask (not ignored as already completed)
    await user.click(reopenedStatusButtons[0])
    await user.click(await screen.findByRole("menuitem", { name: "Completed" }))
    expect(mockUpdateTask).toHaveBeenCalledTimes(2)
  })
})
