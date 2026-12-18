import { act, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import {
  type TriggerBindingRead,
  type TriggerRead,
  triggersGetTriggerRunOrigin,
  triggersListTriggerRuns,
  triggersListTriggerStoppedEvents,
} from "@/client"
import {
  StartedByTrigger,
  TriggerRunsPanel,
  TriggerStoppedEventsPanel,
  triggerRunHref,
} from "@/components/triggers/trigger-runs"
import { useTriggerStoppedEvents } from "@/hooks/use-trigger-runs"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { parseSessionsSessionId, SESSIONS_SESSION_PARAM } from "@/lib/sessions"

let mockCanReadTriggers: boolean | undefined = true

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) =>
    scope === "trigger:read" ? mockCanReadTriggers : true,
}))

jest.mock("@/client", () => ({
  triggersGetTriggerRunOrigin: jest.fn(),
  triggersListTriggerRuns: jest.fn(),
  triggersListTriggerStoppedEvents: jest.fn(),
}))

const TRIGGER: TriggerRead = {
  id: "trigger-1",
  kind: "object_storage",
  name: "New uploads",
  status: "online",
  config: {
    kind: "object_storage",
    source_id: "source-1",
    source_name: "Uploads",
    key_prefix: "",
  },
  bindings: [],
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

function renderWithClient(ui: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(ui, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  })
}

beforeEach(() => {
  jest.clearAllMocks()
  mockCanReadTriggers = true
  jest
    .mocked(triggersListTriggerStoppedEvents)
    .mockResolvedValue({ items: [], has_more: false })
})

/** The page reads stopped events itself; this stands in for it. */
function StoppedEvents({ trigger }: { trigger: TriggerRead }) {
  const events = useTriggerStoppedEvents("workspace-1", trigger.id)
  return <TriggerStoppedEventsPanel events={events} />
}

const WORKFLOW_BINDING: TriggerBindingRead = {
  id: "binding-1",
  trigger_id: "trigger-1",
  target_type: "workflow",
  target_id: "4f1d3b7e-2c4a-4b8e-9f6a-1d2c3b4a5e6f",
  target_name: "Scan file",
  instruction: null,
  status: "online",
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

const AGENT_BINDING: TriggerBindingRead = {
  ...WORKFLOW_BINDING,
  id: "binding-2",
  target_type: "agent",
  target_id: "preset-1",
  target_name: "Triage agent",
  instruction: "Look at it",
}

const AGENT_SESSION_ID = "22222222-2222-4222-8222-222222222222"

describe("triggerRunHref", () => {
  it("opens agent runs in the Sessions view even without an agent preset", () => {
    const href = triggerRunHref("workspace-1", {
      target_type: "agent",
      target_name: "Triage agent",
      wf_exec_id: "agent-turn-1",
      session_id: AGENT_SESSION_ID,
      agent_preset_id: null,
      status: "COMPLETED",
      start_time: "2026-11-27T00:00:00Z",
    })
    expect(href).toBe(
      `/workspaces/workspace-1/sessions?session=${AGENT_SESSION_ID}`
    )
    const parsed = parseSessionsSessionId(
      new URL(href ?? "", "http://localhost").searchParams.get(
        SESSIONS_SESSION_PARAM
      )
    )
    expect(parsed).toBe(AGENT_SESSION_ID)
  })

  it("returns null for an agent run without a session_id", () => {
    expect(
      triggerRunHref("workspace-1", {
        target_type: "agent",
        target_name: "Deleted agent session",
        wf_exec_id: "agent-turn-1",
        session_id: null,
        agent_preset_id: "preset-1",
        status: "FAILED",
        start_time: "2026-11-27T00:00:00Z",
      })
    ).toBeNull()
  })
})

describe("TriggerRunsPanel", () => {
  it("links workflow runs to the run page and agent runs to the session", async () => {
    jest.mocked(triggersListTriggerRuns).mockResolvedValue({
      items: [
        {
          target_type: "workflow",
          target_name: "Scan file",
          wf_exec_id: "wf_abc/exec_def",
          workflow_id: "wf_abc",
          status: "COMPLETED",
          start_time: "2026-11-27T00:00:00Z",
        },
        {
          target_type: "agent",
          target_name: "New uploads",
          wf_exec_id: "agent-turn-1",
          session_id: AGENT_SESSION_ID,
          agent_preset_id: "preset-1",
          status: "RUNNING",
          start_time: "2026-11-27T00:00:00Z",
        },
      ],
      has_more: true,
      next_cursor: "next",
    })

    renderWithClient(
      <TriggerRunsPanel workspaceId="workspace-1" trigger={TRIGGER} />
    )

    expect(
      await screen.findByRole("link", { name: "Scan file" })
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/workflows/wf_abc/executions/exec_def"
    )
    expect(screen.getByRole("link", { name: "New uploads" })).toHaveAttribute(
      "href",
      `/workspaces/workspace-1/sessions?session=${AGENT_SESSION_ID}`
    )
    expect(screen.getByRole("button", { name: "Load more" })).toBeEnabled()
    // Runs only: stopped events are their own tab.
    expect(triggersListTriggerStoppedEvents).not.toHaveBeenCalled()
  })

  it("explains a missing run read scope", async () => {
    jest
      .mocked(triggersListTriggerRuns)
      .mockRejectedValue(Object.assign(new Error("Forbidden"), { status: 403 }))

    renderWithClient(
      <TriggerRunsPanel
        workspaceId="workspace-1"
        trigger={{ ...TRIGGER, kind: "webhook" }}
      />
    )

    expect(
      await screen.findByText(/You need permission to view workflow runs/)
    ).toBeInTheDocument()
  })

  it("filters by status, and by target only when there are several", async () => {
    jest
      .mocked(triggersListTriggerRuns)
      .mockResolvedValue({ items: [], has_more: false })

    const { unmount } = renderWithClient(
      <TriggerRunsPanel
        workspaceId="workspace-1"
        trigger={{ ...TRIGGER, bindings: [WORKFLOW_BINDING] }}
      />
    )
    expect(await screen.findByText(/No runs yet/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Add filter" }))
    expect(screen.queryByRole("option", { name: "Target" })).toBeNull()

    await userEvent.click(await screen.findByText("Status"))
    await userEvent.click(await screen.findByRole("option", { name: "Failed" }))
    await waitFor(() =>
      expect(triggersListTriggerRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: ["FAILED"] })
      )
    )
    expect(
      await screen.findByText("No runs match these filters.")
    ).toBeInTheDocument()
    unmount()

    renderWithClient(
      <TriggerRunsPanel
        workspaceId="workspace-1"
        trigger={{ ...TRIGGER, bindings: [WORKFLOW_BINDING, AGENT_BINDING] }}
      />
    )
    await userEvent.click(
      await screen.findByRole("button", { name: "Add filter" })
    )
    await userEvent.click(await screen.findByText("Target"))
    // Each workflow by name, every agent as one entry.
    expect(await screen.findByText("Scan file")).toBeInTheDocument()
    expect(screen.queryByText("Triage agent")).toBeNull()
    await userEvent.click(screen.getByRole("option", { name: "Agents" }))
    await waitFor(() =>
      expect(triggersListTriggerRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({ targetType: "agent", workflowId: undefined })
      )
    )
    // Deselect Agents and select Scan file.
    await userEvent.click(screen.getByRole("option", { name: "Agents" }))
    await userEvent.click(screen.getByRole("option", { name: "Scan file" }))
    await waitFor(() =>
      expect(triggersListTriggerRuns).toHaveBeenLastCalledWith(
        expect.objectContaining({
          targetType: undefined,
          workflowId: "wf_2phKGOsJwY2Mc8rJj98a2r",
        })
      )
    )
  })

  it("keeps Load more on an empty page that has more after it", async () => {
    // Child runs are filtered out of a page, so one can come back empty.
    jest
      .mocked(triggersListTriggerRuns)
      .mockResolvedValue({ items: [], has_more: true, next_cursor: "next" })

    renderWithClient(
      <TriggerRunsPanel workspaceId="workspace-1" trigger={TRIGGER} />
    )

    expect(
      await screen.findByRole("button", { name: "Load more" })
    ).toBeEnabled()
    expect(screen.queryByText(/No runs yet/)).not.toBeInTheDocument()
  })
})

describe("TriggerStoppedEventsPanel", () => {
  it("shows stopped events with their error", async () => {
    jest.mocked(triggersListTriggerStoppedEvents).mockResolvedValue({
      items: [
        {
          attempts: 8,
          error: "binding b: RPCError: unavailable",
          created_at: "2026-11-27T00:00:00Z",
        },
      ],
      has_more: false,
    })

    renderWithClient(<StoppedEvents trigger={TRIGGER} />)

    expect(await screen.findByText(/^Event received/)).toBeInTheDocument()
    expect(screen.getByText("8 attempts")).toBeInTheDocument()
    expect(
      screen.getByText("binding b: RPCError: unavailable")
    ).toBeInTheDocument()
  })

  it("says when there are none", async () => {
    renderWithClient(<StoppedEvents trigger={TRIGGER} />)

    expect(await screen.findByText("No stopped events.")).toBeInTheDocument()
  })
})

describe("StartedByTrigger", () => {
  it("links back to the trigger that started the run", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-1",
      name: "New uploads",
      kind: "object_storage",
    })

    renderWithClient(
      <StartedByTrigger
        workspaceId="workspace-1"
        target={{ wfExecId: "wf_abc/exec_def" }}
      />
    )

    expect(
      await screen.findByRole("link", { name: "New uploads" })
    ).toHaveAttribute("href", "/workspaces/workspace-1/triggers/trigger-1")
    expect(triggersGetTriggerRunOrigin).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      wfExecId: "wf_abc/exec_def",
      sessionId: undefined,
    })
  })

  it("asks again a bounded number of times while no trigger is found", async () => {
    jest.useFakeTimers()
    try {
      jest
        .mocked(triggersGetTriggerRunOrigin)
        .mockResolvedValueOnce(null)
        .mockResolvedValue({
          trigger_id: "trigger-1",
          name: "New uploads",
          kind: "object_storage",
        })

      renderWithClient(
        <StartedByTrigger
          workspaceId="workspace-1"
          target={{ sessionId: "s" }}
        />
      )
      await act(async () => {
        await jest.advanceTimersByTimeAsync(16_000)
      })

      expect(
        screen.getByRole("link", { name: "New uploads" })
      ).toBeInTheDocument()
      expect(triggersGetTriggerRunOrigin).toHaveBeenCalledTimes(2)
    } finally {
      jest.useRealTimers()
    }
  })

  it("stops asking after the retry bound while none is found", async () => {
    jest.useFakeTimers()
    try {
      jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue(null)

      renderWithClient(
        <StartedByTrigger
          workspaceId="workspace-1"
          target={{ sessionId: "s" }}
        />
      )
      await act(async () => {
        await jest.advanceTimersByTimeAsync(5 * 60_000)
      })

      // The first answer plus 4 retries, then no more.
      expect(triggersGetTriggerRunOrigin).toHaveBeenCalledTimes(5)
    } finally {
      jest.useRealTimers()
    }
  })

  it("renders nothing for a run no trigger started", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue(null)

    const { container } = renderWithClient(
      <StartedByTrigger workspaceId="workspace-1" target={{ sessionId: "s" }} />
    )

    await waitFor(() => expect(triggersGetTriggerRunOrigin).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })

  it("skips the origin lookup when the user lacks trigger:read", async () => {
    mockCanReadTriggers = false

    const { container } = renderWithClient(
      <StartedByTrigger workspaceId="workspace-1" target={{ sessionId: "s" }} />
    )

    await waitFor(() => expect(container).toBeEmptyDOMElement())
    expect(triggersGetTriggerRunOrigin).not.toHaveBeenCalled()
  })

  it("hides a cached origin if trigger:read is later revoked", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-1",
      name: "New uploads",
      kind: "object_storage",
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { container, rerender } = render(
      <QueryClientProvider client={queryClient}>
        <StartedByTrigger
          workspaceId="workspace-1"
          target={{ sessionId: "s" }}
        />
      </QueryClientProvider>
    )

    expect(
      await screen.findByRole("link", { name: "New uploads" })
    ).toBeInTheDocument()

    mockCanReadTriggers = false
    rerender(
      <QueryClientProvider client={queryClient}>
        <StartedByTrigger
          workspaceId="workspace-1"
          target={{ sessionId: "s" }}
        />
      </QueryClientProvider>
    )

    expect(container).toBeEmptyDOMElement()
  })

  it("shows a deleted trigger only when the origin is confirmed deleted", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-gone",
      name: null,
      kind: null,
      deleted: true,
    })

    renderWithClient(
      <StartedByTrigger
        workspaceId="workspace-1"
        target={{ wfExecId: "wf_abc/exec_def" }}
      />
    )

    expect(await screen.findByText("a deleted trigger")).toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })

  it("does not label an unnamed origin as deleted when deleted is false or omitted", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-ext",
      name: null,
      kind: null,
      deleted: false,
    })

    renderWithClient(
      <StartedByTrigger
        workspaceId="workspace-1"
        target={{ wfExecId: "wf_abc/exec_def" }}
      />
    )

    expect(await screen.findByText("a trigger")).toBeInTheDocument()
    expect(screen.queryByText("a deleted trigger")).not.toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })

  it("renders a named extension trigger without a broken trigger-detail link", async () => {
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-eq",
      name: "Firewall queue",
      kind: "event_queue",
      deleted: false,
    })

    renderWithClient(
      <StartedByTrigger
        workspaceId="workspace-1"
        target={{ wfExecId: "wf_abc/exec_def" }}
      />
    )

    expect(await screen.findByText("Firewall queue")).toBeInTheDocument()
    expect(screen.queryByText("a deleted trigger")).not.toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })
})
