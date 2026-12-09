import { act, renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  responseActionsCreateResponseActionRun,
  type WorkflowRunReadMinimal,
  workflowExecutionsSearchWorkflowExecutions,
} from "@/client"
import { useRunResponseAction } from "@/hooks/use-response-actions"
import { useCaseTaskWorkflowRuns } from "@/hooks/use-workflow-runs"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  responseActionsCreateResponseActionRun: jest.fn(),
  workflowExecutionsSearchWorkflowExecutions: jest.fn(),
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

function run(
  status: WorkflowRunReadMinimal["status"],
  closeTime = "2020-01-01T00:00:00Z"
): WorkflowRunReadMinimal {
  return {
    id: "wf_1/exec_1",
    run_id: "run-1",
    start_time: new Date().toISOString(),
    close_time: status === "RUNNING" ? null : closeTime,
    status,
    workflow_type: "DSLWorkflow",
    task_queue: "q",
  } as WorkflowRunReadMinimal
}

function wrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
}

function invalidatedKeys(spy: jest.SpyInstance): unknown[] {
  return spy.mock.calls.map(([filters]) => filters?.queryKey)
}

describe("response action runs refresh the open case", () => {
  afterEach(() => {
    // Restores spies such as the hidden-tab stub, even after a failed test.
    jest.restoreAllMocks()
    jest.useRealTimers()
    jest.mocked(workflowExecutionsSearchWorkflowExecutions).mockReset()
  })

  it("refreshes case activity while a task's run is live", async () => {
    jest.useFakeTimers()
    jest
      .mocked(workflowExecutionsSearchWorkflowExecutions)
      .mockResolvedValue({ items: [run("RUNNING")], has_more: false } as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useCaseTaskWorkflowRuns({ workspaceId: "ws", taskId: "task" }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.runs).toHaveLength(1))

    await act(async () => {
      jest.advanceTimersByTime(15_000)
    })

    expect(invalidatedKeys(invalidate)).toContainEqual(["case"])
  })

  it("leaves the case alone when no run is live", async () => {
    jest.useFakeTimers()
    jest.mocked(workflowExecutionsSearchWorkflowExecutions).mockResolvedValue({
      items: [run("COMPLETED")],
      has_more: false,
    } as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useCaseTaskWorkflowRuns({ workspaceId: "ws", taskId: "task" }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.runs).toHaveLength(1))

    await act(async () => {
      jest.advanceTimersByTime(15_000)
    })

    expect(invalidatedKeys(invalidate)).not.toContainEqual(["case"])
  })

  it("keeps refreshing case activity just after a run ends", async () => {
    jest.useFakeTimers()
    // The outcome is recorded on the case up to ~30 s after the run ends.
    const justEnded = new Date(Date.now() - 5_000).toISOString()
    jest.mocked(workflowExecutionsSearchWorkflowExecutions).mockResolvedValue({
      items: [run("COMPLETED", justEnded)],
      has_more: false,
    } as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useCaseTaskWorkflowRuns({ workspaceId: "ws", taskId: "task" }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.runs).toHaveLength(1))

    await act(async () => {
      jest.advanceTimersByTime(15_000)
    })

    expect(invalidatedKeys(invalidate)).toContainEqual(["case"])
  })

  it("stops refreshing a minute after the last run ended", async () => {
    jest.useFakeTimers()
    const justEnded = new Date(Date.now() - 5_000).toISOString()
    jest.mocked(workflowExecutionsSearchWorkflowExecutions).mockResolvedValue({
      items: [run("COMPLETED", justEnded)],
      has_more: false,
    } as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useCaseTaskWorkflowRuns({ workspaceId: "ws", taskId: "task" }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.runs).toHaveLength(1))

    // The run ended 5 s before the clock started; ticks come every 15 s.
    await act(async () => {
      jest.advanceTimersByTime(30_000)
    })
    invalidate.mockClear()
    await act(async () => {
      jest.advanceTimersByTime(15_000) // 50 s after the run ended
    })
    expect(invalidatedKeys(invalidate)).toContainEqual(["case"])

    invalidate.mockClear()
    await act(async () => {
      jest.advanceTimersByTime(15_000) // 65 s after the run ended
    })
    await act(async () => {
      jest.advanceTimersByTime(60_000)
    })
    expect(invalidatedKeys(invalidate)).not.toContainEqual(["case"])
  })

  it("skips the refresh while the tab is hidden", async () => {
    jest.useFakeTimers()
    jest.spyOn(document, "hidden", "get").mockReturnValue(true)
    jest
      .mocked(workflowExecutionsSearchWorkflowExecutions)
      .mockResolvedValue({ items: [run("RUNNING")], has_more: false } as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useCaseTaskWorkflowRuns({ workspaceId: "ws", taskId: "task" }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.runs).toHaveLength(1))

    await act(async () => {
      jest.advanceTimersByTime(15_000)
    })

    expect(invalidatedKeys(invalidate)).not.toContainEqual(["case"])
  })

  it("refreshes case activity after starting a run", async () => {
    jest
      .mocked(responseActionsCreateResponseActionRun)
      .mockResolvedValue({} as never)
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(() => useRunResponseAction("ws"), {
      wrapper: wrapper(queryClient),
    })

    await act(async () => {
      await result.current.mutateAsync({
        responseActionId: "ra",
        caseTaskId: "task",
      })
    })

    expect(invalidatedKeys(invalidate)).toEqual(
      expect.arrayContaining([["case"], ["case-events"]])
    )
  })
})
