import { act, renderHook, waitFor } from "@testing-library/react"
import type { ChatStatus, UIMessageChunk } from "ai"
import type { ReactNode } from "react"
import {
  type AgentSessionsGetSessionVercelResponse,
  agentSessionsGetSessionVercel,
} from "@/client"
import {
  SubagentStreamContext,
  useSubagentTranscript,
} from "@/hooks/use-subagent-stream"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { SubagentStreamStore } from "@/lib/subagent-stream"

jest.mock("@/client", () => ({
  agentSessionsGetSessionVercel: jest.fn(),
}))

jest.mock("@/lib/api", () => ({ getBaseUrl: () => "https://example.invalid" }))

if (typeof globalThis.structuredClone !== "function") {
  globalThis.structuredClone = ((value: unknown) =>
    JSON.parse(JSON.stringify(value))) as typeof structuredClone
}

const CHILD_ID = "0b5c6f7e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"
const LIVE_CHUNKS: UIMessageChunk[] = [
  { type: "start", messageId: CHILD_ID },
  { type: "text-start", id: "text-1" },
  { type: "text-delta", id: "text-1", delta: "Partial reply" },
]

function savedHistory(text?: string): AgentSessionsGetSessionVercelResponse {
  return {
    id: CHILD_ID,
    messages: text
      ? [
          {
            id: "saved-child-reply",
            role: "assistant",
            parts: [{ type: "text", text }],
          },
        ]
      : [],
  } as AgentSessionsGetSessionVercelResponse
}

function setup() {
  const store = new SubagentStreamStore()
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: 2 } },
  })
  let status: ChatStatus = "streaming"
  let finished = false
  function wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )
  }
  const view = renderHook(
    () => useSubagentTranscript({ sessionId: CHILD_ID, finished }),
    { wrapper }
  )
  function replay() {
    LIVE_CHUNKS.forEach((chunk, index) =>
      store.ingest({ session_id: CHILD_ID, event_id: "event-1", index, chunk })
    )
  }
  return {
    ...view,
    store,
    queryClient,
    replay,
    setStatus(nextStatus: ChatStatus) {
      status = nextStatus
      view.rerender()
    },
    /** The parent's `subagent` call returned: the child settled. */
    finish() {
      finished = true
      view.rerender()
    },
    cleanup() {
      view.unmount()
      store.dispose()
      queryClient.clear()
    },
  }
}

describe("interrupted child transcript recovery", () => {
  beforeEach(() => {
    jest.useFakeTimers()
    jest.mocked(agentSessionsGetSessionVercel).mockReset()
  })

  afterEach(() => {
    jest.clearAllTimers()
    jest.useRealTimers()
  })

  it.each<ChatStatus>(["error", "ready"])(
    "recovers saved history after the parent becomes %s",
    async (status) => {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory())
      const view = setup()
      act(view.replay)
      await waitFor(() => expect(view.result.current.isLive).toBe(true))
      expect(fetchHistory).not.toHaveBeenCalled()

      view.setStatus(status)
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
      expect(view.result.current.isLive).toBe(false)
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Partial reply" })
      )
      expect(view.store.getMessage(CHILD_ID)).toBeDefined()

      fetchHistory.mockResolvedValue(savedHistory("Complete reply"))
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_000)
      })
      await waitFor(() =>
        expect(view.result.current.messages[0]?.parts).toContainEqual(
          expect.objectContaining({ text: "Complete reply" })
        )
      )
      expect(view.store.getMessage(CHILD_ID)).toBeUndefined()
      const requestCount = fetchHistory.mock.calls.length
      await act(async () => {
        await jest.advanceTimersByTimeAsync(9_000)
      })
      expect(fetchHistory).toHaveBeenCalledTimes(requestCount)

      // A later parent reconnect must not replace adopted history with replay.
      view.setStatus("streaming")
      act(view.replay)
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Complete reply" })
      )
      expect(view.store.getMessage(CHILD_ID)).toBeUndefined()
      view.cleanup()
    }
  )

  it("preserves live replay state when reconnecting before history is saved", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockRejectedValue(new Error("History unavailable"))
    const view = setup()
    act(view.replay)
    await waitFor(() => expect(view.result.current.isLive).toBe(true))

    view.setStatus("error")
    await waitFor(() => expect(view.result.current.isError).toBe(true))
    expect(view.result.current.messages[0]?.parts).toContainEqual(
      expect.objectContaining({ text: "Partial reply" })
    )

    view.setStatus("streaming")
    act(() => {
      view.replay()
      view.store.ingest({
        session_id: CHILD_ID,
        event_id: "event-2",
        index: 0,
        chunk: { type: "text-delta", id: "text-1", delta: " continued" },
      })
    })
    await waitFor(() =>
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Partial reply continued" })
      )
    )
    expect(view.result.current.isLive).toBe(true)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(9_000)
    })
    expect(fetchHistory).toHaveBeenCalledTimes(1)
    view.cleanup()
  })

  it.each(["empty", "failed"])(
    "bounds recovery of %s history and lets the user retry",
    async (response) => {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      if (response === "empty") {
        fetchHistory.mockResolvedValue(savedHistory())
      } else {
        fetchHistory.mockRejectedValue(new Error("History unavailable"))
      }
      const view = setup()
      act(view.replay)
      await waitFor(() => expect(view.result.current.isLive).toBe(true))
      view.setStatus("error")
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
      await act(async () => {
        await jest.advanceTimersByTimeAsync(60_001)
      })
      expect(view.result.current.isRecoveryPaused).toBe(true)
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Partial reply" })
      )
      const requestCount = fetchHistory.mock.calls.length
      await act(async () => {
        await view.queryClient.invalidateQueries()
        await jest.advanceTimersByTimeAsync(120_000)
      })
      expect(fetchHistory).toHaveBeenCalledTimes(requestCount)

      fetchHistory.mockResolvedValue(savedHistory("Recovered reply"))
      act(view.result.current.retryRecovery)
      await waitFor(() =>
        expect(view.result.current.messages[0]?.parts).toContainEqual(
          expect.objectContaining({ text: "Recovered reply" })
        )
      )
      expect(view.result.current.isRecoveryPaused).toBe(false)
      expect(view.store.getMessage(CHILD_ID)).toBeUndefined()
      view.cleanup()
    }
  )

  it.each([403, 404])("stops immediately after HTTP %s", async (status) => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockRejectedValue({ status })
    const view = setup()
    view.setStatus("error")
    await waitFor(() => expect(view.result.current.isRecoveryPaused).toBe(true))
    await act(async () => {
      await jest.advanceTimersByTimeAsync(12_000)
    })
    expect(fetchHistory).toHaveBeenCalledTimes(1)

    fetchHistory.mockResolvedValue(savedHistory("Recovered reply"))
    act(view.result.current.retryRecovery)
    await waitFor(() =>
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Recovered reply" })
      )
    )
    expect(view.result.current.isRecoveryPaused).toBe(false)
    view.cleanup()
  })
})

const CHILD_PROMPT = {
  id: "child-prompt",
  role: "user",
  parts: [{ type: "text", text: "Do the task" }],
}

/** The child's history before its run settles: only its task prompt shows. */
function unsettledHistory(): AgentSessionsGetSessionVercelResponse {
  return {
    id: CHILD_ID,
    messages: [CHILD_PROMPT],
  } as AgentSessionsGetSessionVercelResponse
}

describe("finished child transcript", () => {
  beforeEach(() => {
    jest.useFakeTimers()
    jest.mocked(agentSessionsGetSessionVercel).mockReset()
  })

  afterEach(() => {
    jest.clearAllTimers()
    jest.useRealTimers()
  })

  it("keeps the live transcript until the settled history is saved", async () => {
    // The parent's result can reach the browser before the runtime saves the
    // child's history, so the first read sees only the task prompt.
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(unsettledHistory())
    const view = setup()
    act(view.replay)
    await waitFor(() => expect(view.result.current.isLive).toBe(true))

    view.finish()
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    expect(view.result.current.messages[0]?.parts).toContainEqual(
      expect.objectContaining({ text: "Partial reply" })
    )
    expect(view.store.getMessage(CHILD_ID)).toBeDefined()

    fetchHistory.mockResolvedValue(savedHistory("Complete reply"))
    await act(async () => {
      await jest.advanceTimersByTimeAsync(3_000)
    })
    await waitFor(() =>
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Complete reply" })
      )
    )
    expect(view.store.getMessage(CHILD_ID)).toBeUndefined()
    const requestCount = fetchHistory.mock.calls.length
    await act(async () => {
      await jest.advanceTimersByTimeAsync(9_000)
    })
    expect(fetchHistory).toHaveBeenCalledTimes(requestCount)
    view.cleanup()
  })

  it("loads a reloaded child's history once it is saved", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(unsettledHistory())
    const view = setup()
    view.finish()
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    expect(view.result.current.messages).toEqual([])
    expect(view.result.current.isLoading).toBe(true)

    fetchHistory.mockResolvedValue(savedHistory("Complete reply"))
    await act(async () => {
      await jest.advanceTimersByTimeAsync(3_000)
    })
    await waitFor(() =>
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Complete reply" })
      )
    )
    expect(view.result.current.isLoading).toBe(false)
    view.cleanup()
  })

  it("adopts a cancelled child's saved marker without an assistant reply", async () => {
    // A child stopped before replying saves only its cancelled marker, which
    // lists the calls the stop cut short.
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(unsettledHistory())
    const view = setup()
    act(view.replay)
    view.finish()
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))

    const marker = {
      type: "data-cancelled",
      data: { reason: "user_cancel", tool_call_ids: ["call-1"] },
    }
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        CHILD_PROMPT,
        { id: "child-cancelled", role: "system", parts: [marker] },
      ],
    } as AgentSessionsGetSessionVercelResponse)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(3_000)
    })
    await waitFor(() =>
      expect(view.result.current.messages[0]?.parts).toEqual([marker])
    )
    expect(view.store.getMessage(CHILD_ID)).toBeUndefined()
    view.cleanup()
  })
})

describe("persistent peer transcript overlay", () => {
  beforeEach(() => {
    jest.mocked(agentSessionsGetSessionVercel).mockReset()
  })

  it("streams follow-up turn chunks after turn 1 history was adopted and released", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory
      .mockResolvedValueOnce(savedHistory())
      .mockResolvedValue(savedHistory("Partial reply — saved"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let finished = false
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )
    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished,
          keepLiveOverlay: true,
        }),
      { wrapper }
    )

    // Turn 1 streams, settles, adopts history, and calls release().
    act(() => {
      LIVE_CHUNKS.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "turn1-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() => expect(view.result.current.isLive).toBe(true))

    await act(async () => {
      await store.complete()
      status = "ready"
      finished = true
      view.rerender()
    })
    await waitFor(() => {
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Partial reply — saved" })
      )
      expect(store.getMessage(CHILD_ID)).toBeUndefined()
    })

    // Turn 2 wakes the same peer with fresh event IDs while root streams.
    act(() => {
      status = "streaming"
      finished = false
      view.rerender()
      const turn2Chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "t2" },
        { type: "text-delta", id: "t2", delta: "Turn 2 live reply" },
      ]
      turn2Chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "turn2-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })

    await waitFor(() => {
      const texts = view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
      expect(texts).toEqual(["Partial reply — saved", "Turn 2 live reply"])
    })

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not duplicate checkpointed follow-up output on reconnect replay", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "saved-turn-2",
          role: "assistant",
          parts: [
            {
              type: "tool-bash",
              toolCallId: "call-42",
              state: "output-available",
              input: { command: "echo hi" },
              output: "hi",
            },
            { type: "text", text: "Follow-up answer" },
          ],
        },
      ],
    } as AgentSessionsGetSessionVercelResponse)

    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )
    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          keepLiveOverlay: true,
        }),
      { wrapper }
    )

    // Reconnect replays the same checkpointed tool call and answer.
    act(() => {
      const replayChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        {
          type: "tool-input-available",
          toolCallId: "call-42",
          toolName: "bash",
          input: { command: "echo hi" },
        },
        {
          type: "tool-output-available",
          toolCallId: "call-42",
          output: "hi",
        },
        { type: "text-start", id: "t-replay" },
        { type: "text-delta", id: "t-replay", delta: "Follow-up answer" },
        { type: "text-end", id: "t-replay" },
      ]
      replayChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "replay-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })

    await waitFor(() => {
      expect(fetchHistory).toHaveBeenCalledTimes(1)
      expect(store.getMessage(CHILD_ID)).toBeDefined()
    })

    const allParts = view.result.current.messages.flatMap((m) => m.parts)
    const texts = allParts.flatMap((p) => (p.type === "text" ? [p.text] : []))
    const toolCalls = allParts.filter(
      (p) => "toolCallId" in p && p.toolCallId === "call-42"
    )
    expect(texts).toEqual(["Follow-up answer"])
    expect(toolCalls).toHaveLength(1)

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not terminate an active peer stream when an older turn card opens", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory("Turn 1 saved"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // Current turn peer card is streaming live.
    const liveCard = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: false,
          isPeer: true,
          keepLiveOverlay: true,
        }),
      { wrapper }
    )
    act(() => {
      const startChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "live-t1" },
        { type: "text-delta", id: "live-t1", delta: "New progress" },
      ]
      startChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "live-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() =>
      expect(
        liveCard.result.current.messages.flatMap((m) => m.parts)
      ).toContainEqual(expect.objectContaining({ text: "New progress" }))
    )

    // User opens an older turn's historical card for the same peer while live streams.
    const historicalCard = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          isPeer: true,
          keepLiveOverlay: false,
        }),
      { wrapper }
    )
    await waitFor(() => {
      expect(fetchHistory).toHaveBeenCalled()
      expect(historicalCard.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Turn 1 saved" })
      )
    })

    // The active reader must remain open and accept subsequent deltas cleanly.
    act(() => {
      store.ingest({
        session_id: CHILD_ID,
        event_id: "live-e2",
        index: 0,
        peer: "analyst",
        chunk: { type: "text-delta", id: "live-t1", delta: " and more" },
      })
    })
    await waitFor(() =>
      expect(
        liveCard.result.current.messages.flatMap((m) => m.parts)
      ).toContainEqual(
        expect.objectContaining({ text: "New progress and more" })
      )
    )

    historicalCard.unmount()
    liveCard.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("refetches updated peer history when an approval continuation settles", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValueOnce(savedHistory("Before approval"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "ready"
    let finished = true
    let keepLiveOverlay = false
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished,
          isPeer: true,
          keepLiveOverlay,
        }),
      { wrapper }
    )

    // Initial paused history adopted.
    await waitFor(() => {
      expect(fetchHistory).toHaveBeenCalledTimes(1)
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Before approval" })
      )
    })

    // Approval resumes the same turn: root streams and peer emits new output.
    act(() => {
      status = "streaming"
      finished = false
      keepLiveOverlay = true
      view.rerender()
      const resumedChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "resumed-t1" },
        { type: "text-delta", id: "resumed-t1", delta: "After approval" },
      ]
      resumedChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "resumed-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() => {
      const texts = view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
      expect(texts).toEqual(["Before approval", "After approval"])
    })

    // Root settles and `turnLive` (`keepLiveOverlay`) flips false on the same render.
    fetchHistory.mockResolvedValueOnce({
      id: CHILD_ID,
      messages: [
        {
          id: "m1",
          role: "assistant",
          parts: [{ type: "text", text: "Before approval" }],
        },
        {
          id: "m2",
          role: "assistant",
          parts: [{ type: "text", text: "After approval" }],
        },
      ],
    } as AgentSessionsGetSessionVercelResponse)
    await act(async () => {
      await store.complete()
      status = "ready"
      finished = true
      keepLiveOverlay = false
      view.rerender()
    })

    await waitFor(() => {
      expect(fetchHistory).toHaveBeenCalledTimes(2)
      const texts = view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
      expect(texts).toEqual(["Before approval", "After approval"])
      expect(store.getMessage(CHILD_ID)).toBeUndefined()
    })

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("keeps the active peer reader alive when an approval continuation disconnects with error", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory("Before approval"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "ready"
    let finished = true
    let keepLiveOverlay = false
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished,
          isPeer: true,
          keepLiveOverlay,
        }),
      { wrapper }
    )

    await waitFor(() => {
      expect(fetchHistory).toHaveBeenCalledTimes(1)
      expect(view.result.current.messages[0]?.parts).toContainEqual(
        expect.objectContaining({ text: "Before approval" })
      )
    })

    // Approval resumes and streams new output.
    act(() => {
      status = "streaming"
      finished = false
      keepLiveOverlay = true
      view.rerender()
      const resumedChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "cont-t1" },
        { type: "text-delta", id: "cont-t1", delta: "After approval" },
      ]
      resumedChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "cont-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() => {
      const texts = view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
      expect(texts).toEqual(["Before approval", "After approval"])
    })

    // Connection drops (`status = "error"`): live overlay and reader must stay intact.
    await act(async () => {
      status = "error"
      keepLiveOverlay = false
      view.rerender()
      await Promise.resolve()
    })
    expect(store.getMessage(CHILD_ID)).toBeDefined()
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Before approval", "After approval"])

    // Reconnect delivers the next delta on the same open reader without error.
    act(() => {
      status = "streaming"
      keepLiveOverlay = true
      view.rerender()
      store.ingest({
        session_id: CHILD_ID,
        event_id: "cont-e2",
        index: 0,
        peer: "analyst",
        chunk: { type: "text-delta", id: "cont-t1", delta: " resumed" },
      })
    })
    await waitFor(() => {
      const texts = view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
      expect(texts).toEqual(["Before approval", "After approval resumed"])
    })

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("hides a persisted pending approval card when the live terminal tool output arrives", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "pending-msg",
          role: "assistant",
          parts: [
            {
              type: "tool-bash",
              toolCallId: "call-gated",
              state: "input-available",
              input: { command: "echo ok" },
            },
            {
              type: "data-approval-request",
              data: [
                {
                  tool_call_id: "call-gated",
                  tool_name: "bash",
                  args: { command: "echo ok" },
                },
              ],
            },
          ],
        },
      ],
    } as AgentSessionsGetSessionVercelResponse)

    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "ready"
    let finished = true
    let keepLiveOverlay = false
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )
    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished,
          isPeer: true,
          keepLiveOverlay,
        }),
      { wrapper }
    )

    await waitFor(() => {
      expect(
        view.result.current.messages.some((m) =>
          m.parts.some((p) => p.type === "data-approval-request")
        )
      ).toBe(true)
    })

    // Approval executes and streams the terminal tool output live.
    act(() => {
      status = "streaming"
      finished = false
      keepLiveOverlay = true
      view.rerender()
      const outputChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        {
          type: "tool-input-available",
          toolCallId: "call-gated",
          toolName: "bash",
          input: { command: "echo ok" },
        },
        {
          type: "tool-output-available",
          toolCallId: "call-gated",
          output: "ok",
        },
      ]
      outputChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "gated-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })

    await waitFor(() => {
      const parts = view.result.current.messages.flatMap((m) => m.parts)
      expect(parts.some((p) => p.type === "data-approval-request")).toBe(false)
      expect(parts).toContainEqual(
        expect.objectContaining({
          toolCallId: "call-gated",
          state: "output-available",
          output: "ok",
        })
      )
    })

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("inherits the prior turn's adopted baseline on a freshly mounted peer card across delayed checkpointing", async () => {
    jest.useFakeTimers()
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let finished = true
    let keepLiveOverlay = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    try {
      // Turn 1 ran and released with its adopted baseline (`{ texts: 1 }`).
      act(() => {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "t1-e0",
          index: 0,
          peer: "analyst",
          chunk: { type: "start", messageId: CHILD_ID },
        })
      })
      store.release(CHILD_ID, {
        adoptedBaseline: { texts: 1, compactions: 0, cancellations: 0 },
      })

      // Turn 2 wakes the peer with another "Done" before Turn 2 checkpoints.
      fetchHistory
        .mockResolvedValueOnce(savedHistory("Done"))
        .mockResolvedValueOnce(savedHistory("Done"))
      act(() => {
        const chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "new-t1" },
          { type: "text-delta", id: "new-t1", delta: "Done" },
        ]
        chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "new-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })
      const view = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished,
            isPeer: true,
            keepLiveOverlay,
          }),
        { wrapper }
      )
      await waitFor(() => {
        expect(fetchHistory).toHaveBeenCalledTimes(1)
        expect(
          view.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Done", "Done"])
      })

      // Turn settles BEFORE the new checkpoint is saved (server still returns only the earlier "Done").
      await act(async () => {
        await store.complete()
        status = "ready"
        finished = true
        keepLiveOverlay = false
        view.rerender()
      })
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(2))
      // Must NOT confuse the earlier "Done" for the new checkpoint or release prematurely.
      expect(
        view.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Done", "Done"])
      expect(store.getMessage(CHILD_ID)).toBeDefined()

      // Delayed checkpoint lands on the next poll; recovery completes and releases.
      fetchHistory.mockResolvedValueOnce({
        id: CHILD_ID,
        messages: [
          {
            id: "s1",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
          {
            id: "s2",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_000)
      })
      await waitFor(() => {
        expect(fetchHistory).toHaveBeenCalledTimes(3)
        expect(store.getMessage(CHILD_ID)).toBeUndefined()
      })
      expect(
        view.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Done", "Done"])

      view.unmount()
    } finally {
      store.dispose()
      queryClient.clear()
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("does not duplicate saved current output when cache already holds the current checkpoint", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory("Already checkpointed"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    // Warm cache already holds the current checkpoint (no prior release in store).
    queryClient.setQueryData(
      ["chat", CHILD_ID, "workspace-1", "vercel"],
      savedHistory("Already checkpointed")
    )
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    act(() => {
      const chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "warm-t1" },
        { type: "text-delta", id: "warm-t1", delta: "Already checkpointed" },
      ]
      chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "warm-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          isPeer: true,
          keepLiveOverlay: true,
        }),
      { wrapper }
    )

    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Already checkpointed"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not let an older card still recovering from turn 1 release turn 2's live snapshot", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory("Old reply"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turn1Live = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // Turn 1 streams "Done" and settles BEFORE checkpointing (stays dirty & recovering).
    const turn1Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn1Live,
          isPeer: true,
          keepLiveOverlay: turn1Live,
        }),
      { wrapper }
    )
    act(() => {
      const t1Chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "t1" },
        { type: "text-delta", id: "t1", delta: "Done" },
      ]
      t1Chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "t1-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() =>
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Old reply", "Done"])
    )
    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Live = false
      turn1Card.rerender()
    })
    // Turn 1 card is still recovering because server only has "Old reply".
    expect(store.getMessage(CHILD_ID)).toBeDefined()

    // Turn 2 starts while Turn 1 card is still recovering; server now catches up through Turn 1.
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m0",
          role: "assistant",
          parts: [{ type: "text", text: "Old reply" }],
        },
        {
          id: "m1",
          role: "assistant",
          parts: [{ type: "text", text: "Done" }],
        },
      ],
    } as AgentSessionsGetSessionVercelResponse)
    let turn2Live = true
    status = "streaming"
    turn1Card.rerender()
    const turn2Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn2Live,
          isPeer: true,
          keepLiveOverlay: turn2Live,
        }),
      { wrapper }
    )
    act(() => {
      const t2Chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "t2" },
        { type: "text-delta", id: "t2", delta: "Turn 2 reply" },
      ]
      t2Chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "t2-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() =>
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Old reply", "Done", "Turn 2 reply"])
    )

    // Turn 2 settles before Turn 2 checkpoints: Turn 1 card must NOT release Turn 2's snapshot,
    // even across a full 3 s recovery poll cycle.
    jest.useFakeTimers()
    try {
      const callsBeforeSettle = fetchHistory.mock.calls.length
      await act(async () => {
        await store.complete()
        status = "ready"
        turn2Live = false
        turn1Card.rerender()
        turn2Card.rerender()
      })
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThan(
          callsBeforeSettle
        )
      )
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Old reply", "Done", "Turn 2 reply"])
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }

    turn2Card.unmount()
    turn1Card.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not duplicate saved current output on a cold mount when finished is false", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory("Already checkpointed"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status: "streaming" }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    act(() => {
      const chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "cold-t1" },
        { type: "text-delta", id: "cold-t1", delta: "Already checkpointed" },
      ]
      chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "cold-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: false,
          isPeer: true,
          keepLiveOverlay: true,
        }),
      { wrapper }
    )

    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    const texts = view.result.current.messages.flatMap((m) =>
      m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
    )
    expect(texts).toEqual(["Already checkpointed"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not let a previously active turn 1 card release turn 2's live snapshot", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory
      .mockResolvedValueOnce(savedHistory())
      .mockResolvedValue(savedHistory("Old reply"))
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turn1Live = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // Turn 1 card streams, settles, adopts, and releases Turn 1.
    const turn1Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn1Live,
          isPeer: true,
          keepLiveOverlay: turn1Live,
        }),
      { wrapper }
    )
    act(() => {
      const t1Chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "t1" },
        { type: "text-delta", id: "t1", delta: "Old reply" },
      ]
      t1Chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "t1-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() => expect(turn1Card.result.current.isLive).toBe(true))
    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Live = false
      turn1Card.rerender()
    })
    await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())

    // Turn 2 starts while Turn 1 card remains expanded; Turn 2 card mounts.
    let turn2Live = true
    status = "streaming"
    turn1Card.rerender()
    const turn2Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn2Live,
          isPeer: true,
          keepLiveOverlay: turn2Live,
        }),
      { wrapper }
    )
    act(() => {
      const t2Chunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        { type: "text-start", id: "t2" },
        { type: "text-delta", id: "t2", delta: "Current reply" },
      ]
      t2Chunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "t2-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() =>
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Old reply", "Current reply"])
    )

    // Turn 2 settles before checkpointing: Turn 1 card must NOT release Turn 2's snapshot,
    // even across a full 3 s recovery poll cycle.
    jest.useFakeTimers()
    try {
      const callsBeforeSettle = fetchHistory.mock.calls.length
      await act(async () => {
        await store.complete()
        status = "ready"
        turn2Live = false
        turn1Card.rerender()
        turn2Card.rerender()
      })
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThan(
          callsBeforeSettle
        )
      )
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Old reply", "Current reply"])
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }

    turn2Card.unmount()
    turn1Card.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("preserves a repeated reply after reopening Chat when settlement precedes checkpointing", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory("Done"))
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "ready"
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      // Reopened Chat mounts the historical Turn 1 card while idle and loads "Done".
      const turn1Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: true,
            isPeer: true,
            keepLiveOverlay: false,
          }),
        { wrapper }
      )
      await waitFor(() =>
        expect(
          turn1Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Done"])
      )
      expect(store.getBaseline(CHILD_ID).texts).toBe(1)

      // User starts Turn 2: peer replies "Done" again and a new Turn 2 card mounts.
      let turn2Live = true
      status = "streaming"
      turn1Card.rerender()
      const turn2Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn2Live,
            isPeer: true,
            keepLiveOverlay: turn2Live,
          }),
        { wrapper }
      )
      act(() => {
        const chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "reopen-t2" },
          { type: "text-delta", id: "reopen-t2", delta: "Done" },
        ]
        chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "reopen-t2-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })
      await waitFor(() =>
        expect(
          turn2Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Done", "Done"])
      )

      // Settlement arrives before Turn 2 checkpoints (server still returns single "Done").
      await act(async () => {
        await store.complete()
        status = "ready"
        turn2Live = false
        turn1Card.rerender()
        turn2Card.rerender()
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThanOrEqual(2)
      )
      // Must NOT discard Turn 2's "Done" or release the live snapshot.
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Done", "Done"])

      // Once Turn 2 checkpoints on the server, the 3 s recovery poll adopts and releases.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Done", "Done"])

      turn2Card.unmount()
      turn1Card.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("advances baseline when turn 2 overlaps uncheckpointed turn 1 recovery with an identical reply", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory())
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turn1Live = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      const turn1Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn1Live,
            isPeer: true,
            keepLiveOverlay: turn1Live,
          }),
        { wrapper }
      )
      act(() => {
        const t1Chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "ov-t1" },
          { type: "text-delta", id: "ov-t1", delta: "Done" },
        ]
        t1Chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "ov-t1-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })
      await waitFor(() => expect(turn1Card.result.current.isLive).toBe(true))
      await act(async () => {
        await store.complete()
        status = "ready"
        turn1Live = false
        turn1Card.rerender()
      })
      // Turn 1 still recovering (server has not checkpointed Turn 1 yet).
      expect(store.getMessage(CHILD_ID)).toBeDefined()

      // Turn 2 starts before Turn 1 releases; server now catches up through Turn 1 only.
      fetchHistory.mockResolvedValue(savedHistory("Done"))
      let turn2Live = true
      status = "streaming"
      turn1Card.rerender()
      const turn2Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn2Live,
            isPeer: true,
            keepLiveOverlay: turn2Live,
          }),
        { wrapper }
      )
      act(() => {
        const t2Chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "ov-t2" },
          { type: "text-delta", id: "ov-t2", delta: "Done" },
        ]
        t2Chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "ov-t2-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })
      await waitFor(() =>
        expect(
          turn2Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Done", "Done"])
      )

      // Turn 2 settles before Turn 2 checkpoints: Turn 1's "Done" must NOT release Turn 2.
      await act(async () => {
        await store.complete()
        status = "ready"
        turn2Live = false
        turn1Card.rerender()
        turn2Card.rerender()
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThanOrEqual(2)
      )
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Done", "Done"])

      // Once Turn 2 checkpoints, recovery completes and releases the live snapshot.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())

      turn2Card.unmount()
      turn1Card.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("keeps turn 1's uncheckpointed response visible on both cards when turn 2 rolls over before persistence", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory())
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turn1Live = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      const turn1Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn1Live,
            isPeer: true,
            keepLiveOverlay: turn1Live,
          }),
        { wrapper }
      )
      act(() => {
        const t1Chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "ro-t1" },
          {
            type: "text-delta",
            id: "ro-t1",
            delta: "Important first response",
          },
        ]
        t1Chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "ro-t1-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })
      await waitFor(() =>
        expect(
          turn1Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Important first response"])
      )

      // Turn 1 settles before server persistence has saved anything.
      await act(async () => {
        await store.complete()
        status = "ready"
        turn1Live = false
        turn1Card.rerender()
      })
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Important first response"])

      // Turn 2 starts on the same peer while server STILL returns empty history.
      let turn2Live = true
      status = "streaming"
      turn1Card.rerender()
      const turn2Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn2Live,
            isPeer: true,
            keepLiveOverlay: turn2Live,
          }),
        { wrapper }
      )
      act(() => {
        const t2Chunks: UIMessageChunk[] = [
          { type: "start", messageId: CHILD_ID },
          { type: "text-start", id: "ro-t2" },
          { type: "text-delta", id: "ro-t2", delta: "Second response" },
        ]
        t2Chunks.forEach((chunk, index) =>
          store.ingest({
            session_id: CHILD_ID,
            event_id: "ro-t2-e1",
            index,
            peer: "analyst",
            chunk,
          })
        )
      })

      // Neither card loses Turn 1's uncheckpointed response, and carried
      // generations have distinct message IDs so React keys never collide.
      await waitFor(() =>
        expect(
          turn2Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Important first response", "Second response"])
      )
      expect(
        new Set(turn2Card.result.current.messages.map((m) => m.id)).size
      ).toBe(2)
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Important first response"])

      // Turn 2 settles; server catches up through Turn 1 first, then Turn 2.
      fetchHistory.mockResolvedValue(savedHistory("Important first response"))
      await act(async () => {
        await store.complete()
        status = "ready"
        turn2Live = false
        turn1Card.rerender()
        turn2Card.rerender()
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThanOrEqual(2)
      )
      // Turn 2 must stay alive until "Second response" is persisted too.
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Important first response", "Second response"])

      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Important first response" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [{ type: "text", text: "Second response" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())

      turn2Card.unmount()
      turn1Card.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("clears a stale live approval card once recovery loads the completed tool result", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue(savedHistory())
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turnLive = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turnLive,
          isPeer: true,
          keepLiveOverlay: turnLive,
        }),
      { wrapper }
    )
    act(() => {
      const approvalChunks: UIMessageChunk[] = [
        { type: "start", messageId: CHILD_ID },
        {
          type: "data-approval-request",
          data: [
            {
              tool_call_id: "call-decided-elsewhere",
              tool_name: "run_query",
              args: { q: "select 1" },
              status: "pending",
            },
          ],
        } as unknown as UIMessageChunk,
      ]
      approvalChunks.forEach((chunk, index) =>
        store.ingest({
          session_id: CHILD_ID,
          event_id: "appr-e1",
          index,
          peer: "analyst",
          chunk,
        })
      )
    })
    await waitFor(() =>
      expect(
        view.result.current.messages.flatMap((m) => m.parts.map((p) => p.type))
      ).toContain("data-approval-request")
    )

    // Another tab approves and completes the tool; recovery fetches the terminal tool.
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "saved-done-tool",
          role: "assistant",
          parts: [
            {
              type: "tool-run_query",
              toolCallId: "call-decided-elsewhere",
              state: "output-available",
              input: { q: "select 1" },
              output: { rows: 1 },
            },
          ],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)

    await act(async () => {
      await store.complete()
      status = "ready"
      turnLive = false
      view.rerender()
    })
    await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
    expect(
      view.result.current.messages.flatMap((m) => m.parts.map((p) => p.type))
    ).toEqual(["tool-run_query"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("retains and polls for an unobserved peer answer after collapsing before settlement", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory("Earlier reply"))
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "ready"
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      // Turn 1 recorded baseline = 1 ("Earlier reply").
      store.recordPersistedBaseline(CHILD_ID, {
        texts: 1,
        compactions: 0,
        cancellations: 0,
      })

      // Turn 2 streams "Current answer" while the peer card is collapsed (unsubscribed),
      // then root settles before checkpointing.
      status = "streaming"
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "unobs-ans" },
        {
          type: "text-delta" as const,
          id: "unobs-ans",
          delta: "Current answer",
        },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "unobs-ans-e1",
          index,
          peer: "analyst",
          chunk,
        })
      }
      await store.complete()
      status = "ready"

      // Reopen the peer card while server still only returns "Earlier reply".
      const reopened = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: true,
            isPeer: true,
            keepLiveOverlay: false,
          }),
        { wrapper }
      )
      await waitFor(() =>
        expect(
          reopened.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Earlier reply", "Current answer"])
      )
      expect(fetchHistory).toHaveBeenCalledTimes(1)
      expect(store.getUnobservedFloor(CHILD_ID)?.texts).toBe(2)

      // Once the checkpoint lands on the server, the 3 s poll adopts it and clears the floor.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Earlier reply" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [{ type: "text", text: "Current answer" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThanOrEqual(2)
      )
      await waitFor(() =>
        expect(store.getUnobservedFloor(CHILD_ID)).toBeUndefined()
      )
      expect(
        reopened.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier reply", "Current answer"])

      reopened.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("uses server stream_time_ms to preserve repeated replies after multi-message prior turns without pre-turn capture", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      const priorTwoMessages = {
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Earlier reply" }],
          },
          {
            id: "m2",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:02.000Z" },
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse
      fetchHistory.mockResolvedValue(priorTwoMessages)
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turnLive = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
      const view = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turnLive,
            isPeer: true,
            keepLiveOverlay: turnLive,
          }),
        { wrapper }
      )
      act(() => {
        for (const [index, chunk] of [
          { type: "start" as const, messageId: CHILD_ID },
          { type: "text-start" as const, id: "ts-t2" },
          { type: "text-delta" as const, id: "ts-t2", delta: "Done" },
        ].entries()) {
          store.ingest({
            session_id: CHILD_ID,
            event_id: "ts-t2-e1",
            index,
            peer: "analyst",
            stream_time_ms: turn2StartMs,
            chunk,
          })
        }
      })
      await waitFor(() =>
        expect(
          view.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Earlier reply", "Done", "Done"])
      )

      // Settle before Turn 2 checkpoints: old "Done" must NOT release live snapshot.
      await act(async () => {
        await store.complete()
        status = "ready"
        turnLive = false
        view.rerender()
      })
      await waitFor(() =>
        expect(fetchHistory.mock.calls.length).toBeGreaterThanOrEqual(2)
      )
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        view.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier reply", "Done", "Done"])

      // Once Turn 2 checkpoints on the server (>= turn2StartMs), the 3 s poll adopts and releases.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          ...(priorTwoMessages.messages ?? []),
          {
            id: "m3",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:11.000Z" },
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())

      view.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("retains and polls for tool-only output after a peer settles while collapsed", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue(savedHistory("Earlier reply"))
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status: "ready" }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      store.recordPersistedBaseline(CHILD_ID, {
        texts: 1,
        compactions: 0,
        cancellations: 0,
      })

      // Peer emits only a terminal tool result (no new text) while collapsed.
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        {
          type: "tool-input-available" as const,
          toolCallId: "tool-only-1",
          toolName: "run_query",
          input: { q: "select 1" },
        },
        {
          type: "tool-output-available" as const,
          toolCallId: "tool-only-1",
          output: { rows: 42 },
        },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "tool-only-e1",
          index,
          peer: "analyst",
          chunk,
        })
      }
      await store.complete()

      const reopened = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: true,
            isPeer: true,
            keepLiveOverlay: false,
          }),
        { wrapper }
      )
      await waitFor(() =>
        expect(
          reopened.result.current.messages.flatMap((m) =>
            m.parts.map((p) => p.type)
          )
        ).toEqual(["text", "tool-run_query"])
      )
      expect(store.getUnobservedSnapshot(CHILD_ID)).toBeDefined()

      // Once persisted history includes the tool result, the 3 s poll adopts and clears.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Earlier reply" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [
              {
                type: "tool-run_query",
                toolCallId: "tool-only-1",
                state: "output-available",
                input: { q: "select 1" },
                output: { rows: 42 },
              },
            ],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(store.getUnobservedSnapshot(CHILD_ID)).toBeUndefined()
      )

      reopened.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("preserves server stream_time_ms across collapse when a repeated reply settles unobserved", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status: "ready" }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      // No pre-turn baseline captured; peer repeats "Done" while collapsed.
      const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "col-ts" },
        { type: "text-delta" as const, id: "col-ts", delta: "Done" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "col-ts-e1",
          index,
          peer: "analyst",
          stream_time_ms: turn2StartMs,
          chunk,
        })
      }
      await store.complete()

      const reopened = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: true,
            isPeer: true,
            keepLiveOverlay: false,
          }),
        { wrapper }
      )
      await waitFor(() =>
        expect(
          reopened.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Done", "Done"])
      )
      expect(store.getUnobservedSnapshot(CHILD_ID)).toBeDefined()

      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Done" }],
          },
          {
            id: "m2",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:11.000Z" },
            parts: [{ type: "text", text: "Done" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(store.getUnobservedSnapshot(CHILD_ID)).toBeUndefined()
      )

      reopened.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("does not duplicate a peer's first text reply after a tool-only prior turn without pre-turn capture", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m-tool-prior",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [
            {
              type: "tool-run_query",
              toolCallId: "prior-tool-1",
              state: "output-available",
              input: { q: "select 1" },
              output: { rows: 1 },
            },
          ],
        },
        {
          id: "m2",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:11.000Z" },
          parts: [{ type: "text", text: "Current reply" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turnLive = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turnLive,
          isPeer: true,
          keepLiveOverlay: turnLive,
        }),
      { wrapper }
    )
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "chk-cur" },
        { type: "text-delta" as const, id: "chk-cur", delta: "Current reply" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "chk-cur-e1",
          index,
          peer: "analyst",
          stream_time_ms: turn2StartMs,
          chunk,
        })
      }
    })
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Current reply"])

    await act(async () => {
      await store.complete()
      status = "ready"
      turnLive = false
      view.rerender()
    })
    await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Current reply"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("uses server timestamps to preserve fresh compaction and cancellation markers when prior markers exist", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      const priorMarkers = {
        id: CHILD_ID,
        messages: [
          {
            id: "c1",
            role: "system",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [
              {
                type: "data-compaction",
                data: { phase: "completed" },
              },
            ],
          },
          {
            id: "x1",
            role: "system",
            metadata: { created_at: "2025-12-10T00:00:02.000Z" },
            parts: [
              {
                type: "data-cancelled",
                data: { reason: "user" },
              },
            ],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse
      fetchHistory.mockResolvedValue(priorMarkers)
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turnLive = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
      const view = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turnLive,
            isPeer: true,
            keepLiveOverlay: turnLive,
          }),
        { wrapper }
      )
      act(() => {
        for (const [index, chunk] of [
          { type: "start" as const, messageId: CHILD_ID },
          {
            type: "data-compaction" as const,
            data: { phase: "completed" },
          },
          {
            type: "data-cancelled" as const,
            data: { reason: "user" },
          },
        ].entries()) {
          store.ingest({
            session_id: CHILD_ID,
            event_id: "mk-t2-e1",
            index,
            peer: "analyst",
            stream_time_ms: turn2StartMs,
            chunk,
          })
        }
      })

      await waitFor(() =>
        expect(
          view.result.current.messages.flatMap((m) =>
            m.parts.map((p) => p.type)
          )
        ).toEqual([
          "data-compaction",
          "data-cancelled",
          "data-compaction",
          "data-cancelled",
        ])
      )

      // Settle before Turn 2 checkpoints: prior markers must NOT suppress the fresh ones.
      await act(async () => {
        await store.complete()
        status = "ready"
        turnLive = false
        view.rerender()
      })
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(2))
      expect(store.getMessage(CHILD_ID)).toBeDefined()
      expect(
        view.result.current.messages.flatMap((m) => m.parts.map((p) => p.type))
      ).toEqual([
        "data-compaction",
        "data-cancelled",
        "data-compaction",
        "data-cancelled",
      ])

      // Once Turn 2 markers checkpoint with created_at >= turn2StartMs, poll adopts and releases cleanly.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          ...(priorMarkers.messages ?? []),
          {
            id: "c2",
            role: "system",
            metadata: { created_at: "2025-12-10T00:00:11.000Z" },
            parts: [
              {
                type: "data-compaction",
                data: { phase: "completed" },
              },
            ],
          },
          {
            id: "x2",
            role: "system",
            metadata: { created_at: "2025-12-10T00:00:12.000Z" },
            parts: [
              {
                type: "data-cancelled",
                data: { reason: "user" },
              },
            ],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
      expect(
        view.result.current.messages.flatMap((m) => m.parts.map((p) => p.type))
      ).toEqual([
        "data-compaction",
        "data-cancelled",
        "data-compaction",
        "data-cancelled",
      ])

      view.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("keeps earlier persisted turns visible while a peer history refetch is in flight", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    let resolveRefetch:
      | ((value: AgentSessionsGetSessionVercelResponse) => void)
      | undefined
    fetchHistory
      .mockResolvedValueOnce(savedHistory("Turn 1 persisted"))
      .mockImplementationOnce(
        () =>
          new Promise<AgentSessionsGetSessionVercelResponse>((resolve) => {
            resolveRefetch = resolve
          }) as never
      )
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turnLive = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turnLive,
          isPeer: true,
          keepLiveOverlay: turnLive,
        }),
      { wrapper }
    )
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "rf-t2" },
        { type: "text-delta" as const, id: "rf-t2", delta: "Turn 2 live" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "rf-e1",
          index,
          peer: "analyst",
          chunk,
        })
      }
    })
    await waitFor(() =>
      expect(
        view.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Turn 1 persisted", "Turn 2 live"])
    )

    // Settle triggers an in-flight refetch: earlier persisted Turn 1 must remain visible.
    await act(async () => {
      await store.complete()
      status = "ready"
      turnLive = false
      view.rerender()
    })
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(2))
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 persisted", "Turn 2 live"])

    await act(async () => {
      resolveRefetch?.({
        id: CHILD_ID,
        messages: [
          {
            id: "m1",
            role: "assistant",
            parts: [{ type: "text", text: "Turn 1 persisted" }],
          },
          {
            id: "m2",
            role: "assistant",
            parts: [{ type: "text", text: "Turn 2 live" }],
          },
        ],
      } as AgentSessionsGetSessionVercelResponse)
    })
    await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 persisted", "Turn 2 live"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("shows buffered live output when reopening a collapsed peer after a disconnect", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "earlier",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [{ type: "text", text: "Earlier reply" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    // Peer streams while card is collapsed, then connection drops (`status = "error"`).
    const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
    for (const [index, chunk] of [
      { type: "start" as const, messageId: CHILD_ID },
      { type: "text-start" as const, id: "disc-t1" },
      { type: "text-delta" as const, id: "disc-t1", delta: "Current progress" },
    ].entries()) {
      store.ingest({
        session_id: CHILD_ID,
        event_id: "disc-e1",
        index,
        peer: "analyst",
        stream_time_ms: turn2StartMs,
        chunk,
      })
    }
    await new Promise((resolve) => setTimeout(resolve, 10))

    let status: ChatStatus = "error"
    let finished = true
    let keepLiveOverlay = false
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // User reopens the current turn's collapsed peer card while disconnected:
    // buffered live progress must be visible for the attached generation.
    const liveGeneration = store.getGeneration(CHILD_ID)
    const view = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished,
          isPeer: true,
          keepLiveOverlay,
          liveGeneration,
        }),
      { wrapper }
    )
    await waitFor(() =>
      expect(
        view.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier reply", "Current progress"])
    )

    // If the turn later settles before checkpointing, the reopened card keeps showing progress until saved.
    await act(async () => {
      await store.complete()
      status = "ready"
      finished = true
      keepLiveOverlay = false
      view.rerender()
    })
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(2))
    expect(store.getMessage(CHILD_ID)).toBeDefined()
    expect(
      view.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Earlier reply", "Current progress"])

    view.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("releases an archived recovering generation without duplicating when a later turn also checkpoints", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m0",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [{ type: "text", text: "Earlier" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turn1Live = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    const turn1Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn1Live,
          isPeer: true,
          keepLiveOverlay: turn1Live,
        }),
      { wrapper }
    )
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "arch-t1" },
        { type: "text-delta" as const, id: "arch-t1", delta: "First response" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "arch-e1",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
          chunk,
        })
      }
    })
    await waitFor(() =>
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "First response"])
    )

    // Turn 1 settles before checkpointing, then Turn 2 starts and archives Gen 1.
    await act(async () => {
      await store.complete()
      turn1Live = false
      status = "streaming"
      turn1Card.rerender()
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "arch-t2" },
        {
          type: "text-delta" as const,
          id: "arch-t2",
          delta: "Second response",
        },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "arch-e2",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:20.000Z"),
          chunk,
        })
      }
    })

    // Both Turn 1 and Turn 2 land in persisted history before Turn 1 card finishes recovering.
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m0",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [{ type: "text", text: "Earlier" }],
        },
        {
          id: "m1",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:11.000Z" },
          parts: [{ type: "text", text: "First response" }],
        },
        {
          id: "m2",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:21.000Z" },
          parts: [{ type: "text", text: "Second response" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)

    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Card.rerender()
    })
    await waitFor(() =>
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "First response", "Second response"])
    )
    expect(store.getGenerationMessages(CHILD_ID, 1)).toEqual([])

    turn1Card.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("does not let a historical or released peer card claim a newer generation on disconnect", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m1",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [{ type: "text", text: "Turn 1 saved" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)
    const store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turn1Live = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // Turn 1 streams, settles, adopts persisted history, and releases Gen 1.
    const turn1Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn1Live,
          isPeer: true,
          keepLiveOverlay: turn1Live,
        }),
      { wrapper }
    )
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "hist-t1" },
        { type: "text-delta" as const, id: "hist-t1", delta: "Turn 1 saved" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "hist-e1",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:00.500Z"),
          chunk,
        })
      }
    })
    await waitFor(() => expect(turn1Card.result.current.isLive).toBe(true))
    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Live = false
      turn1Card.rerender()
    })
    await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())

    // Turn 2 starts (Gen 2) while Turn 1 card remains mounted, then disconnects (`status = "error"`).
    status = "streaming"
    turn1Card.rerender()
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "hist-t2" },
        {
          type: "text-delta" as const,
          id: "hist-t2",
          delta: "Turn 2 live progress",
        },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "hist-e2",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
          chunk,
        })
      }
    })
    await new Promise((resolve) => setTimeout(resolve, 10))

    act(() => {
      status = "error"
      turn1Card.rerender()
    })

    // Also reopen a historical card (no liveGeneration) and a stale-generation
    // card during the disconnect, alongside the current turn's card.
    const currentGen = store.getGeneration(CHILD_ID)
    expect(currentGen).toBeDefined()
    const reopenedHistoricalCard = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          isPeer: true,
          keepLiveOverlay: false,
        }),
      { wrapper }
    )
    const staleGenerationCard = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          isPeer: true,
          keepLiveOverlay: false,
          liveGeneration: (currentGen ?? 2) - 1,
        }),
      { wrapper }
    )
    const turn2Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: true,
          isPeer: true,
          keepLiveOverlay: false,
          liveGeneration: currentGen,
        }),
      { wrapper }
    )

    await waitFor(() =>
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Turn 1 saved", "Turn 2 live progress"])
    )
    expect(
      reopenedHistoricalCard.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 saved"])
    expect(
      staleGenerationCard.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 saved"])
    expect(
      turn1Card.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 saved"])

    // When parent settles before Turn 2 checkpoints, neither historical card may
    // release Gen 2; Turn 2 keeps displaying live progress until persisted.
    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Card.rerender()
      reopenedHistoricalCard.rerender()
      staleGenerationCard.rerender()
      turn2Card.rerender()
    })
    expect(store.getMessage(CHILD_ID)).toBeDefined()
    expect(
      turn2Card.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 saved", "Turn 2 live progress"])
    expect(
      turn1Card.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Turn 1 saved"])

    turn2Card.unmount()
    staleGenerationCard.unmount()
    reopenedHistoricalCard.unmount()
    turn1Card.unmount()
    store.dispose()
    queryClient.clear()
  })

  it("adopts buffered live output when reopening a collapsed settled card while an older card is still recovering", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m0",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Earlier" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      const store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turn1Live = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      // Turn 1 streams and settles before checkpointing, keeping a store subscriber alive.
      const turn1Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn1Live,
            isPeer: true,
            keepLiveOverlay: turn1Live,
          }),
        { wrapper }
      )
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
      act(() => {
        for (const [index, chunk] of [
          { type: "start" as const, messageId: CHILD_ID },
          { type: "text-start" as const, id: "reopen-s-t1" },
          {
            type: "text-delta" as const,
            id: "reopen-s-t1",
            delta: "First response",
          },
        ].entries()) {
          store.ingest({
            session_id: CHILD_ID,
            event_id: "reopen-s-e1",
            index,
            peer: "analyst",
            stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
            chunk,
          })
        }
      })
      await waitFor(() =>
        expect(
          turn1Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Earlier", "First response"])
      )
      await act(async () => {
        await store.complete()
        status = "ready"
        turn1Live = false
        turn1Card.rerender()
      })

      // Turn 2 runs while Turn 2's card is collapsed (unmounted) and settles before checkpointing.
      // Server still only has "Earlier", so Turn 1's active subscriber remains attached and prevents
      // `store.complete()` from converting Gen 2 into an unobserved snapshot.
      status = "streaming"
      turn1Card.rerender()
      act(() => {
        for (const [index, chunk] of [
          { type: "start" as const, messageId: CHILD_ID },
          { type: "text-start" as const, id: "reopen-s-t2" },
          {
            type: "text-delta" as const,
            id: "reopen-s-t2",
            delta: "Second response",
          },
        ].entries()) {
          store.ingest({
            session_id: CHILD_ID,
            event_id: "reopen-s-e2",
            index,
            peer: "analyst",
            stream_time_ms: Date.parse("2025-12-10T00:00:20.000Z"),
            chunk,
          })
        }
      })
      await act(async () => {
        await store.complete()
        status = "ready"
        turn1Card.rerender()
      })

      const turn2Gen = store.getGeneration(CHILD_ID)
      expect(turn2Gen).toBeDefined()
      expect(store.getUnobservedSnapshot(CHILD_ID)).toBeUndefined()

      // User expands Turn 2's card while settled (`status === "ready"`): it must adopt
      // its matching liveGeneration, show "Second response", and keep recovering until saved.
      const turn2Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: true,
            isPeer: true,
            keepLiveOverlay: false,
            liveGeneration: turn2Gen,
          }),
        { wrapper }
      )

      await waitFor(() =>
        expect(
          turn2Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Earlier", "First response", "Second response"])
      )
      expect(turn2Card.result.current.isLoading).toBe(true)
      expect(store.getMessage(CHILD_ID)).toBeDefined()

      // Once Turn 2 checkpoints on the server, the 3 s recovery poll adopts and releases Gen 2.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m0",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Earlier" }],
          },
          {
            id: "m1",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:11.000Z" },
            parts: [{ type: "text", text: "First response" }],
          },
          {
            id: "m2",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:21.000Z" },
            parts: [{ type: "text", text: "Second response" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() => expect(store.getMessage(CHILD_ID)).toBeUndefined())
      expect(turn2Card.result.current.isLoading).toBe(false)
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "First response", "Second response"])

      turn2Card.unmount()
      turn1Card.unmount()
      store.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })

  it("resets peer generation ownership when SubagentStreamStore is replaced on reconnect", async () => {
    const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
    fetchHistory.mockResolvedValue({
      id: CHILD_ID,
      messages: [
        {
          id: "m0",
          role: "assistant",
          metadata: { created_at: "2025-12-10T00:00:01.000Z" },
          parts: [{ type: "text", text: "Earlier" }],
        },
      ],
    } as unknown as AgentSessionsGetSessionVercelResponse)
    let store = new SubagentStreamStore()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let status: ChatStatus = "streaming"
    let turn1Live = true
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <SubagentStreamContext.Provider
          value={{ store, workspaceId: "workspace-1", status }}
        >
          {children}
        </SubagentStreamContext.Provider>
      </QueryClientProvider>
    )

    // Turn 1 streams Gen 1 on store1 and settles before checkpointing (stays recovering).
    const turn1Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn1Live,
          isPeer: true,
          keepLiveOverlay: turn1Live,
        }),
      { wrapper }
    )
    await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "recon-t1" },
        { type: "text-delta" as const, id: "recon-t1", delta: "Turn 1 reply" },
      ].entries()) {
        store.ingest({
          session_id: CHILD_ID,
          event_id: "recon-e1",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
          chunk,
        })
      }
    })
    await waitFor(() =>
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "Turn 1 reply"])
    )
    await act(async () => {
      await store.complete()
      status = "ready"
      turn1Live = false
      turn1Card.rerender()
    })

    // Reconnect / Retry disposes store1 and mounts a fresh store2 whose generation starts at 1 again.
    const store1 = store
    const store2 = new SubagentStreamStore()
    act(() => {
      store1.dispose()
      store = store2
      status = "streaming"
      turn1Card.rerender()
    })

    // Turn 2 runs on store2 (generation 1) while Turn 1 card remains mounted without liveGeneration.
    let turn2Live = true
    const turn2Card = renderHook(
      () =>
        useSubagentTranscript({
          sessionId: CHILD_ID,
          finished: !turn2Live,
          isPeer: true,
          keepLiveOverlay: turn2Live,
        }),
      { wrapper }
    )
    act(() => {
      for (const [index, chunk] of [
        { type: "start" as const, messageId: CHILD_ID },
        { type: "text-start" as const, id: "recon-t2" },
        {
          type: "text-delta" as const,
          id: "recon-t2",
          delta: "Turn 2 after retry",
        },
      ].entries()) {
        store2.ingest({
          session_id: CHILD_ID,
          event_id: "recon-e2",
          index,
          peer: "analyst",
          stream_time_ms: Date.parse("2025-12-10T00:00:20.000Z"),
          chunk,
        })
      }
    })
    await waitFor(() =>
      expect(
        turn2Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "Turn 2 after retry"])
    )

    // Turn 1 card must NOT attach to store2's generation 1 or display Turn 2's live reply;
    // it preserves its own detached Turn 1 reply until persisted history catches up.
    expect(
      turn1Card.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Earlier", "Turn 1 reply"])

    // When Turn 2 settles before checkpointing, Turn 1 card must NOT release store2's snapshot.
    await act(async () => {
      await store2.complete()
      status = "ready"
      turn2Live = false
      turn1Card.rerender()
      turn2Card.rerender()
    })
    expect(store2.getMessage(CHILD_ID)).toBeDefined()
    expect(
      turn1Card.result.current.messages.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Earlier", "Turn 1 reply"])

    turn2Card.unmount()
    turn1Card.unmount()
    store2.dispose()
    queryClient.clear()
  })

  it("preserves pending peer-history recovery across store replacement when a retry turn does not invoke the peer", async () => {
    jest.useFakeTimers()
    try {
      const fetchHistory = jest.mocked(agentSessionsGetSessionVercel)
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m0",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Earlier" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      let store = new SubagentStreamStore()
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      })
      let status: ChatStatus = "streaming"
      let turn1Live = true
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <SubagentStreamContext.Provider
            value={{ store, workspaceId: "workspace-1", status }}
          >
            {children}
          </SubagentStreamContext.Provider>
        </QueryClientProvider>
      )

      // Turn 1 loads earlier saved history (setting adoptedSessionId) and streams an uncheckpointed reply.
      const turn1Card = renderHook(
        () =>
          useSubagentTranscript({
            sessionId: CHILD_ID,
            finished: !turn1Live,
            isPeer: true,
            keepLiveOverlay: turn1Live,
          }),
        { wrapper }
      )
      await waitFor(() => expect(fetchHistory).toHaveBeenCalledTimes(1))
      act(() => {
        for (const [index, chunk] of [
          { type: "start" as const, messageId: CHILD_ID },
          { type: "text-start" as const, id: "det-t1" },
          {
            type: "text-delta" as const,
            id: "det-t1",
            delta: "Pending Turn 1 reply",
          },
        ].entries()) {
          store.ingest({
            session_id: CHILD_ID,
            event_id: "det-e1",
            index,
            peer: "analyst",
            stream_time_ms: Date.parse("2025-12-10T00:00:10.000Z"),
            chunk,
          })
        }
      })
      await waitFor(() =>
        expect(
          turn1Card.result.current.messages.flatMap((m) =>
            m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
          )
        ).toEqual(["Earlier", "Pending Turn 1 reply"])
      )
      await act(async () => {
        await store.complete()
        status = "ready"
        turn1Live = false
        turn1Card.rerender()
      })

      // Later root turn does not invoke this peer, disconnects, and user clicks Retry (new store).
      const store1 = store
      const store2 = new SubagentStreamStore()
      act(() => {
        store1.dispose()
        store = store2
        status = "streaming"
        turn1Card.rerender()
      })

      // Buffered Turn 1 reply must stay visible across the store swap.
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "Pending Turn 1 reply"])

      // Parent settles while server still hasn't checkpointed; card must keep polling.
      await act(async () => {
        await store2.complete()
        status = "ready"
        turn1Card.rerender()
      })
      expect(turn1Card.result.current.isLoading).toBe(true)

      // Checkpoint finally lands; recovery poll picks it up automatically and stops loading.
      fetchHistory.mockResolvedValue({
        id: CHILD_ID,
        messages: [
          {
            id: "m0",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:01.000Z" },
            parts: [{ type: "text", text: "Earlier" }],
          },
          {
            id: "m1",
            role: "assistant",
            metadata: { created_at: "2025-12-10T00:00:11.000Z" },
            parts: [{ type: "text", text: "Pending Turn 1 reply" }],
          },
        ],
      } as unknown as AgentSessionsGetSessionVercelResponse)
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3_200)
      })
      await waitFor(() =>
        expect(turn1Card.result.current.isLoading).toBe(false)
      )
      expect(
        turn1Card.result.current.messages.flatMap((m) =>
          m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
        )
      ).toEqual(["Earlier", "Pending Turn 1 reply"])

      turn1Card.unmount()
      store2.dispose()
      queryClient.clear()
    } finally {
      jest.clearAllTimers()
      jest.useRealTimers()
    }
  })
})
