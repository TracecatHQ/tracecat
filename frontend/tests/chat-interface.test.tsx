import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ComponentProps } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ChatInterface } from "@/components/chat/chat-interface"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/components/chat/chat-session-pane", () => ({
  AGENT_EXECUTE_REQUIRED_MESSAGE: "agent:execute required",
  ChatSessionPane: ({
    chat,
    mcpEnabled,
    onBeforeSend,
    inputDisabled,
  }: {
    chat?: { id: string }
    mcpEnabled: boolean
    onBeforeSend?: (message: string) => Promise<string | null>
    inputDisabled?: boolean
  }) => (
    <div
      data-mcp-enabled={String(mcpEnabled)}
      data-input-disabled={String(Boolean(inputDisabled))}
      data-testid="chat-session-pane"
    >
      {chat && <p>Transcript of {chat.id}</p>}
      {onBeforeSend && (
        <button type="button" onClick={() => void onBeforeSend("Hello")}>
          Send first message
        </button>
      )}
    </div>
  ),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-1" } }),
}))
const mockCreateChat = jest.fn()
const mockListChats = jest.fn()
const mockGetChat = jest.fn()
const mockGetChatError = jest.fn()
const mockRefetchChat = jest.fn()
jest.mock("@/hooks/use-chat", () => ({
  useListChats: () => ({
    chats: mockListChats(),
    chatsLoading: false,
    chatsError: null,
  }),
  useCreateChat: () => ({
    createChat: mockCreateChat,
    createChatPending: false,
  }),
  useGetChatVercel: () => ({
    chat: mockGetChat(),
    chatLoading: false,
    chatFetching: false,
    chatError: mockGetChatError(),
    refetchChat: mockRefetchChat,
  }),
  useUpdateChat: () => ({ updateChat: jest.fn(), isUpdating: false }),
  parseChatError: (error: unknown) => String(error),
}))
jest.mock("@/hooks/use-chat-preset-manager", () => ({
  useChatPresetManager: () => ({
    selectedPreset: undefined,
    selectedPresetConfig: null,
    selectedPresetConfigError: undefined,
    selectedPresetVersionIsLoading: false,
    selectedPresetId: null,
    selectedPresetVersionId: null,
    handlePresetChange: jest.fn(),
    getPendingPresetSelection: () => ({
      presetId: null,
      versionId: null,
    }),
    presetMenuLabel: "Agents",
    presetMenuDisabled: false,
    showPresetSpinner: false,
  }),
}))
const mockUseChatReadiness = jest.fn()
jest.mock("@/lib/hooks", () => ({
  useChatReadiness: () => mockUseChatReadiness(),
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({ members: [] }),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: jest.fn(),
}))

const mockUseScopeCheck = useScopeCheck as jest.MockedFunction<
  typeof useScopeCheck
>

beforeEach(() => {
  jest.clearAllMocks()
  mockUseChatReadiness.mockReturnValue({
    ready: true,
    loading: false,
    modelInfo: { name: "gpt-test", provider: "openai", baseUrl: null },
  })
  mockListChats.mockReturnValue([])
  mockGetChat.mockReturnValue(undefined)
  mockGetChatError.mockReturnValue(null)
  mockCreateChat.mockResolvedValue({ id: "chat-1" })
})

/** Drive `useScopeCheck` per scope so a single missing scope can be tested. */
function setScopeResult(scope: string, result: boolean | undefined) {
  mockUseScopeCheck.mockImplementation((requested) =>
    requested === scope ? result : true
  )
}

function renderChat(props: Partial<ComponentProps<typeof ChatInterface>> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <ChatInterface
      entityId="workspace-1"
      entityType="copilot"
      surface="workspace-chat"
      {...props}
    />,
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    }
  )
}

function mcpEnabled() {
  return screen.getByTestId("chat-session-pane").dataset.mcpEnabled
}

describe("ChatInterface MCP gating", () => {
  beforeEach(() => {
    mockUseScopeCheck.mockReset()
  })

  it("enables MCP for a copilot session when the role has integration:read", () => {
    setScopeResult("integration:read", true)
    renderChat()
    expect(mcpEnabled()).toBe("true")
  })

  it("disables MCP when the role is missing integration:read", () => {
    setScopeResult("integration:read", false)
    renderChat()
    expect(mcpEnabled()).toBe("false")
  })

  it("keeps MCP off while scopes are still loading", () => {
    setScopeResult("integration:read", undefined)
    renderChat()
    expect(mcpEnabled()).toBe("false")
  })
})

describe("ChatInterface header controls", () => {
  beforeEach(() => {
    mockUseScopeCheck.mockReturnValue(true)
    mockListChats.mockReturnValue([
      {
        id: "chat-1",
        title: "Existing chat",
        created_at: "2026-01-01T00:00:00Z",
      },
    ])
    mockGetChat.mockReturnValue({ id: "chat-1", is_readonly: true })
  })

  it("leaves listing and starting chats to the sidebar on the chat page", () => {
    renderChat({ chatId: "chat-1" })

    expect(screen.getByText("Transcript of chat-1")).toBeInTheDocument()
    expect(screen.queryByText("Chats")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "New chat" })
    ).not.toBeInTheDocument()
  })

  it("keeps both controls where there is no chat sidebar", () => {
    renderChat({ surface: "regular" })

    expect(screen.getByText("Chats")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "New chat" })).toBeEnabled()
  })

  it("creates chats on the server default backend", async () => {
    mockListChats.mockReturnValue([])
    mockGetChat.mockReturnValue(undefined)
    renderChat()

    fireEvent.click(screen.getByRole("button", { name: "Send first message" }))

    await waitFor(() => expect(mockCreateChat).toHaveBeenCalledTimes(1))
    expect(mockCreateChat.mock.calls[0][0].backend_id).toBeUndefined()
  })
})

describe("ChatInterface agent:execute gating", () => {
  beforeEach(() => {
    mockUseScopeCheck.mockReset()
  })

  it("does not create a chat without agent:execute and says why", async () => {
    setScopeResult("agent:execute", false)
    renderChat({ surface: "regular" })

    expect(
      await screen.findByText("agent:execute required")
    ).toBeInTheDocument()
    expect(mockCreateChat).not.toHaveBeenCalled()
    expect(screen.getByRole("button", { name: "New chat" })).toBeDisabled()
  })

  it("auto-creates a chat with agent:execute", async () => {
    setScopeResult("agent:execute", true)
    renderChat({ surface: "regular" })

    await waitFor(() => expect(mockCreateChat).toHaveBeenCalledTimes(1))
    expect(screen.queryByText("agent:execute required")).not.toBeInTheDocument()
  })

  it("waits for scopes to load before creating a chat", async () => {
    setScopeResult("agent:execute", undefined)
    const view = renderChat({ surface: "regular" })

    // Loading scopes hold creation and show no denial.
    expect(mockCreateChat).not.toHaveBeenCalled()
    expect(screen.getByRole("button", { name: "New chat" })).toBeDisabled()
    expect(screen.queryByText("agent:execute required")).not.toBeInTheDocument()

    setScopeResult("agent:execute", true)
    view.rerender(
      <ChatInterface
        entityId="workspace-1"
        entityType="copilot"
        surface="regular"
      />
    )

    await waitFor(() => expect(mockCreateChat).toHaveBeenCalledTimes(1))
  })

  it("holds the first message of a draft chat until agent:execute resolves", async () => {
    // A deferred chat creates its session on the first send.
    setScopeResult("agent:execute", undefined)
    const view = renderChat()

    fireEvent.click(
      await screen.findByRole("button", { name: "Send first message" })
    )
    expect(mockCreateChat).not.toHaveBeenCalled()

    setScopeResult("agent:execute", true)
    view.rerender(
      <ChatInterface
        entityId="workspace-1"
        entityType="copilot"
        surface="workspace-chat"
      />
    )
    fireEvent.click(screen.getByRole("button", { name: "Send first message" }))
    await waitFor(() => expect(mockCreateChat).toHaveBeenCalledTimes(1))
  })
})

describe("ChatInterface model readiness", () => {
  beforeEach(() => {
    mockUseScopeCheck.mockReset()
    setScopeResult("agent:execute", true)
  })

  it("says the default is not enabled here instead of linking to org settings", () => {
    // Changing the org default cannot grant this workspace access to it.
    mockUseChatReadiness.mockReturnValue({
      ready: false,
      loading: false,
      reason: "default_not_enabled",
    })
    renderChat({ surface: "regular" })

    expect(screen.getByText("Default model not enabled")).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /No default model/ })
    ).not.toBeInTheDocument()
  })

  it("says the org disabled the workspace's models when none are left", () => {
    // A subset whose models the org disabled leaves the workspace with none.
    mockUseChatReadiness.mockReturnValue({
      ready: false,
      loading: false,
      reason: "subset_disabled",
    })
    renderChat({ surface: "regular" })

    expect(screen.getByText("Workspace models disabled")).toBeInTheDocument()
    expect(
      screen.getByText(/Ask an organization admin to enable more models/)
    ).toBeInTheDocument()
  })

  it("keeps an existing chat's transcript when no model is usable", () => {
    // Only starting or continuing a chat needs a model; history stays readable.
    mockUseChatReadiness.mockReturnValue({
      ready: false,
      loading: false,
      reason: "default_not_enabled",
    })
    mockListChats.mockReturnValue([
      {
        id: "chat-1",
        title: "Existing chat",
        created_at: "2026-01-01T00:00:00Z",
      },
    ])
    mockGetChat.mockReturnValue({ id: "chat-1", backend_id: "oss" })
    renderChat({ surface: "regular" })

    expect(screen.getByText("Transcript of chat-1")).toBeInTheDocument()
    expect(screen.getByTestId("chat-session-pane")).toHaveAttribute(
      "data-input-disabled",
      "true"
    )
    expect(
      screen.queryByText("Default model not enabled")
    ).not.toBeInTheDocument()
  })

  it("shows the role denial instead of model setup without agent:execute", () => {
    // Model setup is not the viewer's to fix.
    setScopeResult("agent:execute", false)
    mockUseChatReadiness.mockReturnValue({
      ready: false,
      loading: false,
      reason: "no_model",
    })
    renderChat({ surface: "regular" })

    expect(screen.getByText("agent:execute required")).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /No default model/ })
    ).not.toBeInTheDocument()
  })

  it("links to agent settings when the org has no default model", () => {
    mockUseChatReadiness.mockReturnValue({
      ready: false,
      loading: false,
      reason: "no_model",
    })
    renderChat({ surface: "regular" })

    expect(
      screen.getByRole("link", { name: /No default model/ })
    ).toHaveAttribute("href", "/organization/settings/agent")
  })
})

describe("ChatInterface session fetch errors", () => {
  beforeEach(() => {
    mockUseScopeCheck.mockReturnValue(true)
  })

  it("keeps the loaded transcript when a session refetch fails", () => {
    mockGetChat.mockReturnValue({ id: "chat-1", backend_id: "oss" })
    mockGetChatError.mockReturnValue(new Error("boom"))
    renderChat({ chatId: "chat-1" })

    expect(screen.getByText("Transcript of chat-1")).toBeInTheDocument()
    expect(screen.queryByText("Failed to load chat")).not.toBeInTheDocument()
  })

  it("offers a retry when the session never loaded", () => {
    mockGetChatError.mockReturnValue(new Error("boom"))
    renderChat({ chatId: "chat-1" })

    expect(screen.getByText("Failed to load chat")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(mockRefetchChat).toHaveBeenCalledTimes(1)
  })
})
