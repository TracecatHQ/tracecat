import { fireEvent, render, screen } from "@testing-library/react"
import {
  agentChannelBotsListBotChannels,
  type ChannelBotChannel,
  type SessionChannelThread,
} from "@/client"
import { SessionsTable } from "@/components/sessions/sessions-table"
import type { SessionListItem } from "@/lib/agents"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { SESSION_COLUMN_IDS } from "@/lib/sessions"

let mockPreview = true
let mockCanReadAgents = true

jest.mock("@/client", () => ({
  agentChannelBotsListBotChannels: jest.fn(),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) =>
      key === "agent_channels_preview" && mockPreview,
    isLoading: false,
  }),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scope !== "agent:read" || mockCanReadAgents,
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

const ALERTS: ChannelBotChannel = {
  id: "C1",
  name: "alerts",
  is_private: false,
  is_member: true,
}
const INCIDENTS: ChannelBotChannel = {
  id: "C2",
  name: "incidents",
  is_private: true,
  is_member: true,
}

function thread(channelId: string): SessionChannelThread {
  return { bot_id: "bot-1", provider: "slack", provider_channel_id: channelId }
}

function sessionItem(
  id: string,
  channelThread: SessionChannelThread | null
): SessionListItem {
  return {
    id,
    title: `Session ${id}`,
    entity_type: "external_channel",
    entity_id: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    parent_workflow: null,
    trigger: null,
    created_by: null,
    statusGroup: "completed",
    derivedStatus: "COMPLETED",
    statusLabel: "Completed",
    statusPriority: 0,
    statusTone: "success",
    pendingApprovalCount: 0,
    lastError: null,
    channelThread,
  }
}

function renderRows(
  sessions: SessionListItem[],
  options?: {
    columns?: typeof SESSION_COLUMN_IDS
    onSelect?: (id: string) => void
  }
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <SessionsTable
        sessions={sessions}
        columns={options?.columns ?? SESSION_COLUMN_IDS}
        selectedId={null}
        deletingId={null}
        hasMore={false}
        isLoadingMore={false}
        onLoadMore={() => {}}
        onSelect={options?.onSelect ?? (() => {})}
      />
    </QueryClientProvider>
  )
}

describe("SessionsTable thread channel", () => {
  beforeEach(() => {
    mockPreview = true
    mockCanReadAgents = true
    jest.mocked(agentChannelBotsListBotChannels).mockReset()
    jest.mocked(agentChannelBotsListBotChannels).mockResolvedValue({
      items: [ALERTS, INCIDENTS],
      next_cursor: null,
      has_more: false,
    })
  })

  it("names each linked session's channel from one read of its bot", async () => {
    renderRows([
      sessionItem("public", thread("C1")),
      sessionItem("private", thread("C2")),
    ])

    expect(await screen.findByText("#alerts")).toBeInTheDocument()
    expect(screen.getByText("incidents")).toBeInTheDocument()
    expect(screen.getAllByLabelText("Private channel")).toHaveLength(1)
    expect(agentChannelBotsListBotChannels).toHaveBeenCalledTimes(1)
    expect(agentChannelBotsListBotChannels).toHaveBeenCalledWith({
      workspaceId: "workspace-test",
      botId: "bot-1",
      limit: 100,
    })
  })

  it("links the channel badge to its Slack thread", async () => {
    const threadUrl = "https://app.slack.com/client/T1/C1/thread/C1-1.2"
    renderRows([
      sessionItem("linked", { ...thread("C1"), thread_url: threadUrl }),
      sessionItem("plain", thread("C2")),
    ])

    const link = await screen.findByRole("link", { name: /#alerts/ })
    expect(link).toHaveAttribute("href", threadUrl)
    expect(link).toHaveAttribute("target", "_blank")
    expect(screen.getByText("incidents").closest("a")).toBeNull()
  })

  it("shows nothing for a channel the bot's first page does not name", async () => {
    renderRows([
      sessionItem("known", thread("C1")),
      sessionItem("unknown", thread("C9")),
    ])

    expect(await screen.findByText("#alerts")).toBeInTheDocument()
    expect(screen.getAllByLabelText("Slack")).toHaveLength(1)
    expect(screen.queryByText("C9")).not.toBeInTheDocument()
  })

  it("reads no channels for an unlinked session", () => {
    renderRows([sessionItem("unlinked", null)])

    expect(screen.getByText("Session unlinked")).toBeInTheDocument()
    expect(screen.queryByLabelText("Slack")).not.toBeInTheDocument()
    expect(agentChannelBotsListBotChannels).not.toHaveBeenCalled()
  })

  it.each([
    ["the preview entitlement", () => (mockPreview = false)],
    ["agent:read", () => (mockCanReadAgents = false)],
  ])("reads no channels without %s", (_, closeGate) => {
    closeGate()
    renderRows([sessionItem("linked", thread("C1"))])

    expect(screen.getByText("Session linked")).toBeInTheDocument()
    expect(screen.queryByLabelText("Slack")).not.toBeInTheDocument()
    expect(agentChannelBotsListBotChannels).not.toHaveBeenCalled()
  })
})

describe("SessionsTable status", () => {
  it("lists sessions flat, each with its status icon", () => {
    mockPreview = false
    renderRows([
      { ...sessionItem("a", null), statusGroup: "approval_required" },
      { ...sessionItem("b", null), statusGroup: "error" },
      sessionItem("c", null),
    ])

    expect(screen.getByLabelText("Approval required")).toBeInTheDocument()
    expect(screen.getByLabelText("Error")).toBeInTheDocument()
    expect(screen.getByLabelText("Completed")).toBeInTheDocument()
    expect(screen.queryByRole("button", { expanded: true })).toBeNull()
  })

  it("aligns the title header with the first status cell", () => {
    mockPreview = false
    renderRows([sessionItem("aligned", null)])

    const header = screen.getByText("Title")
    const headerGrid = header.parentElement
    const status = screen.getByLabelText("Completed")
    const row = status.closest('[role="button"]')

    expect(headerGrid?.firstElementChild).toBe(header)
    expect(header).toHaveClass("pl-1.5")
    expect(headerGrid).toHaveClass("pr-4")
    expect(row?.firstElementChild).toContainElement(status)
    expect(row).toHaveClass("pr-4")
    expect(row?.getAttribute("style")).toBe(headerGrid?.getAttribute("style"))
  })
})

describe("SessionsTable source", () => {
  it("labels a channel-started session as a chat", () => {
    mockPreview = false
    renderRows([sessionItem("slack", null)])

    expect(screen.getByText("Chat")).toBeInTheDocument()
    // Only the workflow column header, not a "Workflow" source badge.
    expect(screen.getAllByText("Workflow")).toHaveLength(1)
  })

  it("labels a trigger-started preset session as Trigger with a link and keeps test chats as Test", () => {
    mockPreview = false
    const onSelect = jest.fn()
    renderRows(
      [
        {
          ...sessionItem("triggered", null),
          title: "Triage alert 4412",
          entity_type: "agent_preset",
          trigger: {
            id: "00000000-0000-4000-8000-000000000099",
            name: "hourly-triage",
            kind: "schedule",
          },
        },
        {
          ...sessionItem("manual-test", null),
          title: "trying a new prompt",
          entity_type: "agent_preset",
          trigger: null,
        },
      ],
      { onSelect }
    )

    const link = screen.getByRole("link", { name: /Trigger.*hourly-triage/ })
    expect(link).toHaveAttribute(
      "href",
      "/workspaces/workspace-test/triggers/00000000-0000-4000-8000-000000000099"
    )
    expect(screen.getByText("hourly-triage")).toHaveClass("truncate")
    expect(screen.getByText("Test")).toBeInTheDocument()

    // Clicking the trigger link must not open the session side pane.
    fireEvent.click(link)
    expect(onSelect).not.toHaveBeenCalled()
  })

  it("renders a deleted or unreadable trigger as an unlinked Trigger badge", () => {
    mockPreview = false
    renderRows([
      {
        ...sessionItem("deleted-trigger", null),
        entity_type: "agent_preset",
        trigger: {
          id: null,
          name: null,
          kind: null,
        },
      },
    ])

    const badge = screen.getByText("Trigger")
    expect(badge).toBeInTheDocument()
    expect(badge.closest("a")).toBeNull()
    expect(screen.queryByText("Test")).not.toBeInTheDocument()
  })

  it("renders a named extension trigger as an unlinked badge with its name", () => {
    mockPreview = false
    renderRows([
      {
        ...sessionItem("eq-trigger", null),
        entity_type: "agent_preset",
        trigger: {
          id: "00000000-0000-4000-8000-000000000088",
          name: "firewall-queue",
          kind: "event_queue",
        },
      },
    ])

    const name = screen.getByText("firewall-queue")
    expect(name).toBeInTheDocument()
    expect(name.closest("a")).toBeNull()
  })

  it("respects saved-view column settings when source is hidden", () => {
    mockPreview = false
    renderRows(
      [
        {
          ...sessionItem("triggered", null),
          entity_type: "agent_preset",
          trigger: {
            id: "00000000-0000-4000-8000-000000000099",
            name: "hourly-triage",
            kind: "schedule",
          },
        },
      ],
      { columns: ["workflow", "updated_at"] }
    )

    expect(screen.queryByText("hourly-triage")).not.toBeInTheDocument()
    expect(screen.queryByText("Source")).not.toBeInTheDocument()
  })
})

describe("SessionsTable workflow", () => {
  it("links a workflow session to the run that started it", () => {
    mockPreview = false
    renderRows([
      {
        ...sessionItem("run", null),
        entity_type: "workflow",
        parent_workflow: {
          id: "00000000-0000-4000-8000-000000000001",
          title: "Triage alert",
          alias: "triage",
          wf_exec_id: "wf_short/exec_9",
        },
      },
    ])

    expect(screen.getByRole("link", { name: "triage" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-test/workflows/wf_short/executions/exec_9"
    )
  })

  it("links a channel thread to its run and keeps the thread's title", () => {
    mockPreview = false
    renderRows([
      {
        ...sessionItem("thread", null),
        title: "Phishing thread",
        entity_type: "external_channel",
        parent_workflow: {
          id: "00000000-0000-4000-8000-000000000001",
          title: "Triage alert",
          alias: "triage",
          wf_exec_id: "wf_short/exec_9",
        },
      },
    ])

    expect(screen.getByText("Phishing thread")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "triage" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-test/workflows/wf_short/executions/exec_9"
    )
  })

  it("links to the workflow when no run is recorded", () => {
    mockPreview = false
    renderRows([
      {
        ...sessionItem("old", null),
        entity_type: "workflow",
        parent_workflow: { id: "wf-1", title: "Triage alert" },
      },
    ])

    expect(screen.getByRole("link", { name: "Triage alert" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-test/workflows/wf-1"
    )
  })
})
