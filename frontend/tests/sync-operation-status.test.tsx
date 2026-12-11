import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  type SyncOperationRead,
  workflowsGetSyncOperation,
  workflowsListSyncOperations,
  workflowsRetrySyncOperation,
} from "@/client"
import { GitSyncActionBar } from "@/components/workspace-sync/git-sync-action-bar"
import {
  SyncOperationIndicator,
  SyncOperationStatus,
} from "@/components/workspace-sync/sync-operation-status"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  workflowsGetSyncOperation: jest.fn(),
  workflowsListSyncOperations: jest.fn(),
  workflowsRetrySyncOperation: jest.fn(),
}))

const operation: SyncOperationRead = {
  id: "operation-test",
  direction: "push",
  status: "ready",
  stage: "awaiting_confirmation",
  created_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-02T00:00:00Z",
  diff_count: 51,
  can_retry: false,
  preview_revision: 1,
  state_revision: 3,
  inputs: {
    id: "operation-test",
    direction: "push",
    push: { branch: "sync/test", message: "Sync test resources" },
  },
}
function mountStatus(existingClient?: QueryClient) {
  const client =
    existingClient ??
    new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    })
  // Model the connected view's subscription to this local import counter.
  client.setQueryDefaults(["workspace-sync-preview-revision"], {
    gcTime: Infinity,
  })
  return {
    ...render(
      <QueryClientProvider client={client}>
        <SyncOperationStatus workspaceId="workspace-test" />
      </QueryClientProvider>
    ),
    client,
  }
}

function mountIndicator(existingClient?: QueryClient, label = "Push actions") {
  const client =
    existingClient ??
    new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    })
  return {
    ...render(
      <QueryClientProvider client={client}>
        <GitSyncActionBar
          label={label}
          actions={<SyncOperationIndicator workspaceId="workspace-test" />}
        >
          <div />
        </GitSyncActionBar>
      </QueryClientProvider>
    ),
    client,
  }
}

beforeEach(() => {
  jest.clearAllMocks()
  jest.mocked(workflowsGetSyncOperation).mockResolvedValue(operation)
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [operation] })
})

it.each([
  ["ready", "awaiting_confirmation"],
  ["expired", "awaiting_confirmation"],
  ["completed", "finished"],
] as const)(
  "shows nothing when the latest operation is %s",
  async (status, stage) => {
    jest.mocked(workflowsListSyncOperations).mockResolvedValue({
      items: [{ ...operation, status, stage }],
    })
    const view = mountStatus()
    await waitFor(() => expect(workflowsListSyncOperations).toHaveBeenCalled())
    await act(async () => {
      await Promise.resolve()
    })
    expect(view.container).toBeEmptyDOMElement()
    view.unmount()
  }
)

it("says a push is applying in the background", async () => {
  jest.mocked(workflowsListSyncOperations).mockResolvedValue({
    items: [{ ...operation, status: "applying", stage: "applying" }],
  })
  const view = mountStatus()
  expect(
    await screen.findByText(
      "Pushing to sync/test in the background. You can leave this page."
    )
  ).toBeInTheDocument()
  view.unmount()
})

it("shows the failure reason and retries a failed pull", async () => {
  const failed: SyncOperationRead = {
    ...operation,
    direction: "pull",
    status: "failed",
    stage: "applying",
    data_applied: true,
    can_retry: true,
    diff_count: 0,
    error: "Sync failed at this stage. Retry to resume the operation.",
    inputs: {
      id: operation.id,
      direction: "pull",
      pull: { commit_sha: "a".repeat(40) },
    },
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  jest.mocked(workflowsRetrySyncOperation).mockResolvedValue({
    ...failed,
    status: "applying",
    can_retry: false,
  })
  const view = mountStatus()
  const notice = await screen.findByRole("alert")
  expect(notice).toHaveTextContent("Last pull did not finish.")
  expect(notice).toHaveTextContent(
    "Workspace changes were already imported and will not be imported again."
  )
  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  await waitFor(() =>
    expect(workflowsRetrySyncOperation).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-test",
        operationId: operation.id,
      })
    )
  )
  view.unmount()
})

it("shows a retryable push failure inside Push actions without an alert bar", async () => {
  const user = userEvent.setup()
  const failed: SyncOperationRead = {
    ...operation,
    status: "failed",
    stage: "applying",
    can_retry: true,
    error: "The push could not be completed.",
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  jest.mocked(workflowsRetrySyncOperation).mockResolvedValue({
    ...failed,
    status: "applying",
    can_retry: false,
  })
  const view = mountIndicator()
  const actions = screen.getByRole("group", { name: "Push actions" })
  const chip = await within(actions).findByRole("button", {
    name: "Push failed",
  })

  expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  chip.focus()
  expect(chip).toHaveFocus()
  await user.keyboard("{Enter}")
  expect(
    await screen.findByText("Last push did not finish")
  ).toBeInTheDocument()
  expect(
    screen.getByText("The push could not be completed.")
  ).toBeInTheDocument()
  const retry = screen.getByRole("button", { name: "Retry" })
  expect(retry).toHaveFocus()
  expect(retry).not.toHaveAttribute("tabindex", "-1")
  await user.click(retry)
  await waitFor(() =>
    expect(workflowsRetrySyncOperation).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: "workspace-test",
        operationId: failed.id,
      })
    )
  )
  view.unmount()
})

it("closes a hover-open card without stealing focus from another input", async () => {
  const failed: SyncOperationRead = {
    ...operation,
    status: "failed",
    stage: "applying",
    can_retry: true,
    error: "The push could not be completed.",
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  const view = mountIndicator()
  const actions = screen.getByRole("group", { name: "Push actions" })
  const chip = await within(actions).findByRole("button", {
    name: "Push failed",
  })
  const input = document.createElement("input")
  document.body.appendChild(input)
  input.focus()
  jest.useFakeTimers()
  try {
    const user = userEvent.setup({
      advanceTimers: jest.advanceTimersByTime,
    })
    await user.hover(chip)
    act(() => {
      jest.advanceTimersByTime(100)
    })
    expect(screen.getByText("Last push did not finish")).toBeInTheDocument()
    expect(input).toHaveFocus()
    await user.unhover(chip)
    act(() => {
      jest.advanceTimersByTime(150)
    })
    expect(
      screen.queryByText("Last push did not finish")
    ).not.toBeInTheDocument()
    expect(input).toHaveFocus()
  } finally {
    view.unmount()
    input.remove()
    jest.useRealTimers()
  }
})

it("keeps a hover-open card open when its trigger is clicked", async () => {
  const failed: SyncOperationRead = {
    ...operation,
    status: "failed",
    stage: "applying",
    can_retry: true,
    error: "The push could not be completed.",
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  const view = mountIndicator()
  const actions = screen.getByRole("group", { name: "Push actions" })
  const chip = await within(actions).findByRole("button", {
    name: "Push failed",
  })
  jest.useFakeTimers()
  try {
    const user = userEvent.setup({
      advanceTimers: jest.advanceTimersByTime,
    })
    await user.hover(chip)
    act(() => {
      jest.advanceTimersByTime(100)
    })
    expect(screen.getByText("Last push did not finish")).toBeInTheDocument()
    await user.click(chip)
    await user.unhover(chip)
    act(() => {
      jest.advanceTimersByTime(150)
    })
    expect(screen.getByText("Last push did not finish")).toBeInTheDocument()
  } finally {
    view.unmount()
    jest.useRealTimers()
  }
})

it("returns focus to the trigger when Escape closes a pressed hover-open card", async () => {
  const failed: SyncOperationRead = {
    ...operation,
    status: "failed",
    stage: "applying",
    can_retry: true,
    error: "The push could not be completed.",
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  const view = mountIndicator()
  const actions = screen.getByRole("group", { name: "Push actions" })
  const chip = await within(actions).findByRole("button", {
    name: "Push failed",
  })
  jest.useFakeTimers()
  try {
    const user = userEvent.setup({
      advanceTimers: jest.advanceTimersByTime,
    })
    await user.hover(chip)
    act(() => {
      jest.advanceTimersByTime(100)
    })
    const retry = screen.getByRole("button", { name: "Retry" })
    await user.hover(retry)
    retry.focus()
    fireEvent.pointerDown(retry, { pointerType: "mouse" })
    await user.keyboard("{Escape}")
    expect(
      screen.queryByText("Last push did not finish")
    ).not.toBeInTheDocument()
    expect(chip).toHaveFocus()
  } finally {
    view.unmount()
    jest.useRealTimers()
  }
})

it("shows pull import and retry errors in the failure card", async () => {
  const user = userEvent.setup()
  const failed: SyncOperationRead = {
    ...operation,
    direction: "pull",
    status: "failed",
    stage: "applying",
    data_applied: true,
    can_retry: true,
    error: "Pull follow-up work failed.",
    inputs: {
      id: operation.id,
      direction: "pull",
      pull: { commit_sha: "a".repeat(40) },
    },
  }
  jest
    .mocked(workflowsListSyncOperations)
    .mockResolvedValue({ items: [failed] })
  jest
    .mocked(workflowsRetrySyncOperation)
    .mockRejectedValue(new Error("Retry failed"))
  const view = mountIndicator(undefined, "Pull actions")
  const actions = screen.getByRole("group", { name: "Pull actions" })
  await user.click(
    await within(actions).findByRole("button", { name: "Pull failed" })
  )
  expect(
    await screen.findByText(
      "Workspace changes were already imported and will not be imported again."
    )
  ).toBeInTheDocument()
  await user.click(screen.getByRole("button", { name: "Retry" }))
  expect(
    await screen.findByText("Could not retry. Refresh and try again.")
  ).toBeInTheDocument()
  view.unmount()
})

it.each([
  [
    "push",
    "Pushing…",
    "Pushing to sync/test in the background. You can leave this page.",
  ],
  [
    "pull",
    "Pulling…",
    "Pulling into the workspace in the background. You can leave this page.",
  ],
] as const)(
  "shows an applying %s chip and its message",
  async (direction, label, message) => {
    jest.mocked(workflowsListSyncOperations).mockResolvedValue({
      items: [
        {
          ...operation,
          direction,
          status: "applying",
          stage: "applying",
        },
      ],
    })
    const user = userEvent.setup()
    const view = mountIndicator()
    const actions = screen.getByRole("group", { name: "Push actions" })
    const chip = await within(actions).findByRole("button", { name: label })

    await user.click(chip)
    expect(await screen.findByText(message)).toBeInTheDocument()
    view.unmount()
  }
)

it.each([
  ["ready", "awaiting_confirmation", false],
  ["completed", "finished", false],
  ["failed", "applying", false],
] as const)(
  "hides an indicator for a %s operation that cannot be retried",
  async (status, stage, canRetry) => {
    jest.mocked(workflowsListSyncOperations).mockResolvedValue({
      items: [{ ...operation, status, stage, can_retry: canRetry }],
    })
    const view = mountIndicator()
    const actions = screen.getByRole("group", { name: "Push actions" })
    await waitFor(() => expect(workflowsListSyncOperations).toHaveBeenCalled())
    expect(within(actions).queryByRole("button")).not.toBeInTheDocument()
    view.unmount()
  }
)

it("stops polling history when every operation is terminal", async () => {
  jest.useFakeTimers()
  try {
    jest.mocked(workflowsListSyncOperations).mockResolvedValue({
      items: [
        { ...operation, status: "completed", stage: "finished", diff_count: 0 },
      ],
    })
    const view = mountStatus()
    await act(async () => {
      await jest.advanceTimersByTimeAsync(0)
    })
    const calls = jest.mocked(workflowsListSyncOperations).mock.calls.length
    expect(calls).toBeGreaterThan(0)
    await act(async () => {
      jest.advanceTimersByTime(6000)
    })
    expect(workflowsListSyncOperations).toHaveBeenCalledTimes(calls)
    view.unmount()
  } finally {
    jest.useRealTimers()
  }
})

it("keeps observing an active operation and notifies composers when it imports", async () => {
  jest.useFakeTimers()
  try {
    const active = {
      ...operation,
      direction: "pull" as const,
      diff_count: 0,
      status: "running" as const,
      stage: "preparing" as const,
    }
    jest
      .mocked(workflowsListSyncOperations)
      .mockResolvedValue({ items: [active] })
    jest.mocked(workflowsGetSyncOperation).mockResolvedValue({
      ...active,
      status: "applying",
      stage: "finishing",
      data_applied: true,
    })
    const view = mountStatus()
    await act(async () => {
      await jest.advanceTimersByTimeAsync(0)
    })
    const previousRevision =
      view.client.getQueryData<number>([
        "workspace-sync-preview-revision",
        "workspace-test",
      ]) ?? 0
    await act(async () => {
      await jest.advanceTimersByTimeAsync(1500)
    })
    expect(workflowsGetSyncOperation).toHaveBeenCalledWith({
      workspaceId: "workspace-test",
      operationId: operation.id,
    })
    expect(
      view.client.getQueryData([
        "workspace-sync-preview-revision",
        "workspace-test",
      ])
    ).toBe(previousRevision + 1)
    view.unmount()
  } finally {
    jest.useRealTimers()
  }
})

it.each([
  ["push", false],
  ["pull", false],
  ["push", true],
  ["pull", true],
] as const)(
  "announces a new remote %s completion after an empty baseline (remount=%s)",
  async (direction, remount) => {
    jest.mocked(workflowsListSyncOperations).mockResolvedValue({ items: [] })
    let view = mountStatus()
    const { client } = view
    await waitFor(() =>
      expect(
        client.getQueryData(["sync-operations", "workspace-test", undefined])
      ).toEqual({ items: [] })
    )
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
    const revisionKey = ["workspace-sync-preview-revision", "workspace-test"]
    client.setQueryData(revisionKey, 5)
    const remote = {
      ...operation,
      id: "completed-in-another-tab",
      direction,
      status: "completed" as const,
      stage: "finished" as const,
      diff_count: 0,
      data_applied: direction === "pull",
    }
    jest
      .mocked(workflowsListSyncOperations)
      .mockResolvedValue({ items: [remote] })
    if (remount) {
      view.unmount()
      client.removeQueries({ queryKey: ["sync-operations", "workspace-test"] })
      view = mountStatus(client)
    } else {
      await act(async () => {
        await client.invalidateQueries({
          queryKey: ["sync-operations", "workspace-test"],
        })
      })
    }
    await waitFor(() => expect(client.getQueryData(revisionKey)).toBe(6))
    await act(async () => {
      await client.invalidateQueries({
        queryKey: ["sync-operations", "workspace-test"],
      })
    })
    expect(client.getQueryData(revisionKey)).toBe(6)
    view.unmount()
    client.clear()
  }
)
