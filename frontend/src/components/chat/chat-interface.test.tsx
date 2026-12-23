import { act, render, screen, waitFor } from "@testing-library/react"
import {
  type AgentSessionsGetSessionVercelResponse,
  triggersGetTriggerRunOrigin,
} from "@/client"
import { ChatInterface } from "@/components/chat/chat-interface"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { WORKSPACE_CHAT_NEW_EVENT } from "@/lib/workspace-chat-location"

let mockChat: AgentSessionsGetSessionVercelResponse | undefined

jest.mock("@/client", () => ({
  triggersGetTriggerRunOrigin: jest.fn(),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-1" } }),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => false,
    isLoading: false,
  }),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/hooks/use-chat", () => ({
  parseChatError: () => "Error",
  useAgentBackends: () => ({
    backends: [],
    backendsLoading: false,
    backendsReady: true,
    backendsError: null,
    refetchBackends: jest.fn(),
  }),
  useCreateChat: () => ({
    createChat: jest.fn(),
    createChatPending: false,
  }),
  useGetChatVercel: () => ({
    chat: mockChat,
    chatLoading: false,
    chatError: null,
    refetchChat: jest.fn(),
  }),
  useListChats: () => ({
    chats: [],
    chatsLoading: false,
    chatsError: null,
  }),
  useUpdateChat: () => ({
    updateChat: jest.fn(),
    isUpdating: false,
  }),
}))

jest.mock("@/hooks/use-chat-preset-manager", () => ({
  useChatPresetManager: () => ({
    selectedPreset: undefined,
    selectedPresetConfig: undefined,
    selectedPresetConfigError: null,
    selectedPresetVersionIsLoading: false,
    selectedPresetId: null,
    selectedPresetVersionId: null,
    handlePresetChange: jest.fn(),
    getPendingPresetSelection: () => ({ presetId: null, versionId: null }),
    presetMenuLabel: "Preset",
    presetMenuDisabled: false,
    showPresetSpinner: false,
  }),
}))

jest.mock("@/lib/hooks", () => ({
  useChatReadiness: () => ({
    ready: true,
    loading: false,
    reason: null,
    modelInfo: { name: "test-model", provider: "openai" },
  }),
}))

jest.mock("@/components/chat/chat-session-pane", () => ({
  AGENT_EXECUTE_REQUIRED_MESSAGE: "Agent execute required",
  ChatSessionPane: () => <div data-testid="chat-session-pane" />,
}))

jest.mock("@/components/chat/chat-history-dropdown", () => ({
  ChatHistoryDropdown: () => <div data-testid="chat-history-dropdown" />,
}))

function renderChat(chatId: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <ChatInterface
        chatId={chatId}
        entityType="copilot"
        entityId="workspace-1"
        surface="workspace-chat"
      />
    </QueryClientProvider>
  )
}

function makeAgentSession(
  overrides: Partial<
    Extract<AgentSessionsGetSessionVercelResponse, { created_by: unknown }>
  > = {}
): AgentSessionsGetSessionVercelResponse {
  return {
    id: "session-1",
    workspace_id: "workspace-1",
    title: "Triggered run",
    created_by: null,
    entity_type: "agent_preset",
    entity_id: "preset-1",
    channel_context: null,
    tools: null,
    mcp_integrations: null,
    agent_preset_id: "preset-1",
    agent_preset_version_id: null,
    harness_type: null,
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
    messages: [],
    ...overrides,
  }
}

describe("ChatInterface StartedByTrigger", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockChat = undefined
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-1",
      name: "Daily triage",
      kind: "schedule",
    })
  })

  it("shows Started by link in the header for a trigger-started session", async () => {
    mockChat = makeAgentSession({ created_by: null })
    renderChat("session-1")

    expect(await screen.findByText("Started by")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Daily triage" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/triggers/trigger-1"
    )
    expect(triggersGetTriggerRunOrigin).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      wfExecId: undefined,
      sessionId: "session-1",
    })
  })

  it("hides Started by and skips origin lookup for a person-started session", async () => {
    mockChat = makeAgentSession({ created_by: "user-1" })
    renderChat("session-1")

    expect(await screen.findByTestId("chat-session-pane")).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.queryByText("Started by")).not.toBeInTheDocument()
    })
    expect(triggersGetTriggerRunOrigin).not.toHaveBeenCalled()
  })

  it("hides Started by and skips origin lookup for a legacy chat without created_by", async () => {
    mockChat = {
      id: "session-1",
      title: "Legacy chat",
      user_id: "user-1",
      entity_type: "copilot",
      entity_id: "workspace-1",
      tools: [],
      created_at: "2026-12-08T00:00:00Z",
      updated_at: "2026-12-08T00:00:00Z",
      messages: [],
    }
    renderChat("session-1")

    expect(await screen.findByTestId("chat-session-pane")).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.queryByText("Started by")).not.toBeInTheDocument()
    })
    expect(triggersGetTriggerRunOrigin).not.toHaveBeenCalled()
  })
})

describe("ChatInterface workspace chat URL", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockChat = undefined
    window.history.replaceState(null, "", "/workspaces/workspace-1/chat")
  })

  it("returns to a draft when the sidebar asks for a new chat", async () => {
    mockChat = makeAgentSession({ created_by: "user-1" })
    renderChat("session-1")
    await waitFor(() =>
      expect(window.location.pathname).toBe(
        "/workspaces/workspace-1/chat/session-1"
      )
    )

    act(() => {
      window.dispatchEvent(new Event(WORKSPACE_CHAT_NEW_EVENT))
    })

    await waitFor(() =>
      expect(window.location.pathname).toBe("/workspaces/workspace-1/chat")
    )
  })
})
