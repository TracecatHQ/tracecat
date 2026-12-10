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

  it("isolates an older superseded turn's peer card from the current turn's live output on disconnect", async () => {
    const store = new SubagentStreamStore()
    mockUseGetChatVercel.mockImplementation(
      ({ chatId }: { chatId?: string }) => ({
        chat:
          chatId === PEER_A
            ? {
                id: PEER_A,
                messages: [
                  {
                    id: "pa-turn1",
                    role: "assistant",
                    metadata: { created_at: "2025-12-10T00:00:01.000Z" },
                    parts: [{ type: "text", text: "Turn 1 persisted" }],
                  },
                ],
              }
            : undefined,
        chatLoading: false,
        chatFetching: false,
        chatError: null,
      })
    )

    const turn1Messages: UIMessage[] = [
      {
        id: "t1-a",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_spawn",
            toolCallId: "spawn-1",
            state: "output-available",
            input: { name: "analyst", task: "Initial check" },
            output: {
              session_id: PEER_A,
              peer: "analyst",
              status: "completed",
            },
          } as never,
        ],
      },
    ]
    const turn2Messages: UIMessage[] = [
      {
        id: "t2-a",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_send",
            toolCallId: "send-2",
            state: "output-available",
            input: { peer: "analyst", message: "Follow up" },
            output: { session_id: PEER_A, status: "sent" },
          } as never,
        ],
      },
    ]

    for (const [index, chunk] of [
      { type: "start", messageId: PEER_A },
      { type: "text-start", id: "t2-live" },
      { type: "text-delta", id: "t2-live", delta: "Turn 2 buffered live" },
    ].entries()) {
      store.ingest({
        session_id: PEER_A,
        event_id: "ev-t2",
        index,
        peer: "analyst",
        stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
        chunk: chunk as never,
      })
    }
    await new Promise((resolve) => setTimeout(resolve, 10))

    render(
      <WorkspaceIdProvider workspaceId="workspace-1">
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "error" }}
        >
          <ChatVerbosityContext.Provider value="default">
            <div data-testid="turn-1">
              <AgentTurn
                messages={turn1Messages}
                startedAt={null}
                isLive={false}
                isSuperseded
                status="error"
                lastMessageId="t2-a"
              />
            </div>
            <div data-testid="turn-2">
              <AgentTurn
                messages={turn2Messages}
                startedAt={null}
                isLive={false}
                isSuperseded={false}
                status="error"
                lastMessageId="t2-a"
              />
            </div>
          </ChatVerbosityContext.Provider>
        </SubagentStreamContext.Provider>
      </WorkspaceIdProvider>
    )

    const turn1 = screen.getByTestId("turn-1")
    const turn2 = screen.getByTestId("turn-2")
    expect(
      await within(turn2).findByText("Turn 2 buffered live")
    ).toBeInTheDocument()
    expect(within(turn1).getByText("Turn 1 persisted")).toBeInTheDocument()
    expect(
      within(turn1).queryByText("Turn 2 buffered live")
    ).not.toBeInTheDocument()
    act(() => store.dispose())
  })

  it("does not display a finished recovering peer from turn 1 as running in an unrelated turn 2", async () => {
    const store = new SubagentStreamStore()
    // Simulate Turn 1's peer finishing while a Turn 1 card subscriber keeps its snapshot in store.
    const unsub = store.subscribe(PEER_A, () => {})
    for (const [index, chunk] of [
      { type: "start", messageId: PEER_A },
      { type: "text-start", id: "t1-fin" },
      { type: "text-delta", id: "t1-fin", delta: "Turn 1 finished output" },
    ].entries()) {
      store.ingest({
        session_id: PEER_A,
        event_id: "ev-t1-fin",
        index,
        peer: "analyst",
        chunk: chunk as never,
      })
    }
    await store.complete()

    const turn2Messages: UIMessage[] = [
      {
        id: "t2-unrelated",
        role: "assistant",
        parts: [{ type: "text", text: "Answering directly without peers." }],
      },
    ]

    render(
      <WorkspaceIdProvider workspaceId="workspace-1">
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          <ChatVerbosityContext.Provider value="default">
            <AgentTurn
              messages={turn2Messages}
              startedAt={null}
              isLive
              isSuperseded={false}
              status="streaming"
              lastMessageId="t2-unrelated"
            />
          </ChatVerbosityContext.Provider>
        </SubagentStreamContext.Provider>
      </WorkspaceIdProvider>
    )

    expect(screen.queryByTestId("peer-threads")).not.toBeInTheDocument()
    expect(screen.queryByText("Turn 1 finished output")).not.toBeInTheDocument()
    act(() => {
      unsub()
      store.dispose()
    })
  })

  it("retains a closed buffered peer snapshot when the settled turn anchors that session", async () => {
    const store = new SubagentStreamStore()
    const unsub = store.subscribe(PEER_A, () => {})
    for (const [index, chunk] of [
      { type: "start", messageId: PEER_A },
      { type: "text-start", id: "late-t1" },
      {
        type: "text-delta",
        id: "late-t1",
        delta: "Late anchored buffered output",
      },
    ].entries()) {
      store.ingest({
        session_id: PEER_A,
        event_id: "ev-late",
        index,
        peer: "analyst",
        chunk: chunk as never,
      })
    }
    await store.complete()

    const settledMessages: UIMessage[] = [
      {
        id: "t2-anchored",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_send",
            toolCallId: "send-late",
            state: "output-available",
            input: { peer: "analyst", message: "Check again" },
            output: { session_id: PEER_A, status: "sent" },
          } as never,
        ],
      },
    ]

    render(
      <WorkspaceIdProvider workspaceId="workspace-1">
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "ready" }}
        >
          <ChatVerbosityContext.Provider value="default">
            <AgentTurn
              messages={settledMessages}
              startedAt={null}
              isLive={false}
              isSuperseded={false}
              status="ready"
              lastMessageId="t2-anchored"
            />
          </ChatVerbosityContext.Provider>
        </SubagentStreamContext.Provider>
      </WorkspaceIdProvider>
    )

    expect(
      await within(screen.getByTestId("peer-threads")).findByText(
        "Late anchored buffered output"
      )
    ).toBeInTheDocument()
    act(() => {
      unsub()
      store.dispose()
    })
  })
})
