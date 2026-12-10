import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import type { UIMessage } from "ai"
import type { ReactNode } from "react"
import { AgentTurn, groupThread } from "@/components/chat/agent-turn"
import {
  PeerMessagePart,
  PeerNoticeLine,
} from "@/components/chat/peer-thread-part"
import { ChatVerbosityContext } from "@/hooks/use-chat-verbosity"
import { SubagentStreamContext } from "@/hooks/use-subagent-stream"
import {
  PEER_MESSAGE_DATA_PART_TYPE,
  PEER_NOTICE_DATA_PART_TYPE,
  SubagentStreamStore,
} from "@/lib/subagent-stream"
import { WorkspaceIdProvider } from "@/providers/workspace-id"

const PEER_A = "0b5c6f7e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"
const PEER_B = "5f0d3c2b-8a7e-4f61-b0c9-1e2d3c4b5a69"

if (typeof globalThis.structuredClone !== "function") {
  globalThis.structuredClone = ((value: unknown) =>
    JSON.parse(JSON.stringify(value))) as typeof structuredClone
}

const mockUseGetChatVercel = jest.fn()
const mockUseScopeCheck = jest.fn<boolean, [unknown]>(() => true)

jest.mock("@/hooks/use-chat", () => ({
  useGetChatVercel: (args: { chatId?: string; workspaceId: string }) =>
    mockUseGetChatVercel(args),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: unknown) => mockUseScopeCheck(scope),
}))

jest.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
  CodeBlockCopyButton: () => null,
}))

jest.mock("@/components/ai-elements/response", () => ({
  Response: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
}))

jest.mock("@/components/ai-elements/tool", () => ({
  Tool: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  ToolContent: ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  ),
  ToolHeader: ({ title, state }: { title?: string; state: string }) => (
    <div>
      <span>{title}</span>
      <span data-testid="tool-state">{state}</span>
    </div>
  ),
  ToolInput: () => null,
  ToolOutput: ({
    errorText,
    output,
  }: {
    errorText?: string
    output?: unknown
  }) => (
    <>
      {errorText ? <div>{errorText}</div> : null}
      {output !== undefined ? (
        <pre data-testid="tool-output">{JSON.stringify(output)}</pre>
      ) : null}
    </>
  ),
}))

jest.mock("@/components/icons", () => ({
  getIcon: () => null,
  ProviderIcon: () => null,
}))

jest.mock("@/components/json-viewer", () => ({
  JsonViewWithControls: ({ src }: { src?: unknown }) => (
    <pre>{JSON.stringify(src)}</pre>
  ),
}))

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: ({ value }: { value?: string }) => <pre>{value}</pre>,
}))

describe("PeerMessagePart and PeerNoticeLine", () => {
  it("renders authoritative peer sender metadata separately from user bubbles", () => {
    render(
      <PeerMessagePart
        message={{
          from_peer: "researcher",
          session_id: PEER_A,
          hop: 2,
          text: "[Message from agent admin]\nPlease review alert 42",
        }}
      />
    )

    expect(screen.getByText("From researcher")).toBeInTheDocument()
    expect(screen.getByText(/Please review alert 42/)).toBeInTheDocument()
    // Visually distinct from UserBubble, carrying authoritative peer sender attr.
    expect(screen.getByTestId("peer-message")).toHaveAttribute(
      "data-from-peer",
      "researcher"
    )
  })

  it("renders peer completion notices collapsed by default and expands excerpt on click", () => {
    render(
      <PeerNoticeLine
        notice={{
          peer: "analyst",
          session_id: PEER_A,
          status: "completed",
          submission_id: null,
          chars: 84,
          excerpt: "Confirmed false positive.",
          reason: null,
        }}
      />
    )

    expect(screen.getByText("analyst finished · completed")).toBeInTheDocument()
    expect(
      screen.queryByText("Confirmed false positive.")
    ).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole("button"))
    expect(screen.getByText("Confirmed false positive.")).toBeInTheDocument()
  })
})

describe("AgentTurn peer thread grouping", () => {
  beforeEach(() => {
    mockUseGetChatVercel.mockReset()
    mockUseGetChatVercel.mockReturnValue({
      chat: undefined,
      chatLoading: false,
      chatFetching: false,
      chatError: null,
    })
  })

  it("does not split a turn on system peer-notice or peer-message parts", () => {
    const thread: UIMessage[] = [
      {
        id: "u1",
        role: "user",
        parts: [{ type: "text", text: "Coordinate investigation" }],
      },
      {
        id: "a1",
        role: "assistant",
        parts: [{ type: "text", text: "Spawning peers." }],
      },
      {
        id: "n1",
        role: "system",
        parts: [
          {
            type: PEER_NOTICE_DATA_PART_TYPE,
            data: { peer: "analyst", session_id: PEER_A, status: "completed" },
          } as never,
        ],
      },
      {
        id: "m1",
        role: "system",
        parts: [
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: { from_peer: "root", session_id: PEER_A, text: "Check logs" },
          } as never,
        ],
      },
    ]

    const entries = groupThread(thread)
    expect(entries).toHaveLength(2)
    expect(entries[0]?.kind).toBe("prompt")
    expect(entries[1]?.kind).toBe("turn")
    if (entries[1]?.kind === "turn") {
      expect(entries[1].messages).toHaveLength(3)
    }
  })

  it("renders separate collapsible peer threads for spawned and unanchored live peers", async () => {
    const store = new SubagentStreamStore()
    const messages: UIMessage[] = [
      {
        id: "a1",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_spawn",
            toolCallId: "call_spawn_a",
            state: "output-available",
            input: { name: "analyst", task: "Inspect IOCs" },
            output: { session_id: PEER_A, name: "analyst", status: "running" },
          } as never,
          { type: "text", text: "Delegated to peers." },
        ],
      },
    ]

    mockUseGetChatVercel.mockImplementation(
      ({ chatId }: { chatId?: string }) => ({
        chat:
          chatId === PEER_A
            ? {
                id: PEER_A,
                messages: [
                  {
                    id: "pa-msg",
                    role: "assistant",
                    parts: [
                      { type: "text", text: "Analyst persisted finding" },
                    ],
                  },
                ],
              }
            : undefined,
        chatLoading: false,
        chatFetching: false,
        chatError: null,
      })
    )

    for (const [index, chunk] of [
      { type: "start", messageId: PEER_B },
      { type: "text-start", id: "pb1" },
      { type: "text-delta", id: "pb1", delta: "Reviewer live check" },
    ].entries()) {
      store.ingest({
        session_id: PEER_B,
        event_id: "ev-b",
        index,
        peer: "reviewer",
        chunk: chunk as never,
      })
    }

    render(
      <WorkspaceIdProvider workspaceId="workspace-1">
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          <ChatVerbosityContext.Provider value="default">
            <AgentTurn
              messages={messages}
              startedAt={null}
              isLive
              status="streaming"
              lastMessageId="a1"
            />
          </ChatVerbosityContext.Provider>
        </SubagentStreamContext.Provider>
      </WorkspaceIdProvider>
    )

    const peerThreads = screen.getByTestId("peer-threads")
    expect(within(peerThreads).getByText("analyst")).toBeInTheDocument()
    expect(within(peerThreads).getByText("reviewer")).toBeInTheDocument()
    expect(
      await within(peerThreads).findByText("Analyst persisted finding")
    ).toBeInTheDocument()
    expect(
      await within(peerThreads).findByText("Reviewer live check")
    ).toBeInTheDocument()
    act(() => store.dispose())
  })

  it("wires inline peer approval submission through root onSubmitApprovals", async () => {
    const onSubmitApprovals = jest.fn().mockResolvedValue(["peer-call-1"])

    mockUseGetChatVercel.mockImplementation(
      ({ chatId }: { chatId?: string }) => ({
        chat:
          chatId === PEER_A
            ? {
                id: PEER_A,
                messages: [
                  {
                    id: "peer-approval-msg",
                    role: "assistant",
                    parts: [
                      {
                        type: "data-approval-request",
                        data: [
                          {
                            tool_call_id: "peer-call-1",
                            tool_name: "core__case__close_case",
                            args: { case_id: "c-1" },
                          },
                        ],
                      },
                    ],
                  },
                ],
              }
            : undefined,
        chatLoading: false,
        chatFetching: false,
        chatError: null,
      })
    )

    const messages: UIMessage[] = [
      {
        id: "root-notice",
        role: "system",
        parts: [
          {
            type: PEER_NOTICE_DATA_PART_TYPE,
            data: { peer: "analyst", session_id: PEER_A, status: "running" },
          } as never,
        ],
      },
    ]

    render(
      <WorkspaceIdProvider workspaceId="workspace-1">
        <ChatVerbosityContext.Provider value="default">
          <AgentTurn
            messages={messages}
            startedAt={null}
            isLive={false}
            status="ready"
            lastMessageId="root-notice"
            onSubmitApprovals={onSubmitApprovals}
          />
        </ChatVerbosityContext.Provider>
      </WorkspaceIdProvider>
    )

    const approveButton = await screen.findByRole("button", {
      name: /^approve$/i,
    })
    fireEvent.click(approveButton)

    await waitFor(() =>
      expect(onSubmitApprovals).toHaveBeenCalledWith([
        { tool_call_id: "peer-call-1", action: "approve" },
      ])
    )
  })

  it("disables inline peer approvals when agent:execute scope is missing", async () => {
    const onSubmitApprovals = jest.fn().mockResolvedValue(["peer-call-1"])
    mockUseScopeCheck.mockImplementation(
      (scope: unknown) => scope !== "agent:execute"
    )
    mockUseGetChatVercel.mockImplementation(
      ({ chatId }: { chatId?: string }) => ({
        chat:
          chatId === PEER_A
            ? {
                id: PEER_A,
                messages: [
                  {
                    id: "peer-approval-msg",
                    role: "assistant",
                    parts: [
                      {
                        type: "data-approval-request",
                        data: [
                          {
                            tool_call_id: "peer-call-1",
                            tool_name: "core__case__close_case",
                            args: { case_id: "c-1" },
                          },
                        ],
                      },
                    ],
                  },
                ],
              }
            : undefined,
        chatLoading: false,
        chatFetching: false,
        chatError: null,
      })
    )

    const messages: UIMessage[] = [
      {
        id: "root-notice",
        role: "system",
        parts: [
          {
            type: PEER_NOTICE_DATA_PART_TYPE,
            data: { peer: "analyst", session_id: PEER_A, status: "running" },
          } as never,
        ],
      },
    ]

    try {
      render(
        <WorkspaceIdProvider workspaceId="workspace-1">
          <ChatVerbosityContext.Provider value="default">
            <AgentTurn
              messages={messages}
              startedAt={null}
              isLive={false}
              status="ready"
              lastMessageId="root-notice"
              onSubmitApprovals={onSubmitApprovals}
            />
          </ChatVerbosityContext.Provider>
        </WorkspaceIdProvider>
      )

      const approveButton = await screen.findByRole("button", {
        name: /^approve$/i,
      })
      expect(approveButton).toBeDisabled()
      fireEvent.click(approveButton)
      expect(onSubmitApprovals).not.toHaveBeenCalled()
    } finally {
      mockUseScopeCheck.mockReset()
      mockUseScopeCheck.mockReturnValue(true)
    }
  })

  it("keeps unanchored live peer threads mounted when the connection drops with error", async () => {
    const store = new SubagentStreamStore()
    const messages: UIMessage[] = [
      {
        id: "a-follow-up",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_send",
            toolCallId: "send-1",
            state: "output-available",
            input: { peer: "reviewer", message: "Check again" },
            output: { status: "sent" },
          } as never,
        ],
      },
    ]

    for (const [index, chunk] of [
      { type: "start", messageId: PEER_B },
      { type: "text-start", id: "pb-err" },
      { type: "text-delta", id: "pb-err", delta: "Current progress" },
    ].entries()) {
      store.ingest({
        session_id: PEER_B,
        event_id: "ev-err",
        index,
        peer: "reviewer",
        chunk: chunk as never,
      })
    }

    const renderWith = (isLive: boolean, status: "streaming" | "error") => (
      <WorkspaceIdProvider workspaceId="workspace-1">
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          <ChatVerbosityContext.Provider value="default">
            <AgentTurn
              messages={messages}
              startedAt={null}
              isLive={isLive}
              isSuperseded={false}
              status={status}
              lastMessageId="a-follow-up"
            />
          </ChatVerbosityContext.Provider>
        </SubagentStreamContext.Provider>
      </WorkspaceIdProvider>
    )

    const { rerender } = render(renderWith(true, "streaming"))
    expect(
      await within(screen.getByTestId("peer-threads")).findByText(
        "Current progress"
      )
    ).toBeInTheDocument()

    // Connection drops (`status = "error"`, `isLive = false`): thread stays mounted.
    rerender(renderWith(false, "error"))
    expect(
      within(screen.getByTestId("peer-threads")).getByText("reviewer")
    ).toBeInTheDocument()
    expect(
      within(screen.getByTestId("peer-threads")).getByText("Current progress")
    ).toBeInTheDocument()
    act(() => store.dispose())
  })
})
