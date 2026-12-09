/**
 * @jest-environment node
 */
import type { UIMessage, UIMessageChunk } from "ai"
import {
  type AgentChunkData,
  collectTurnPeers,
  getPeerSpawnInfo,
  getSubagentSessionId,
  PEER_MESSAGE_DATA_PART_TYPE,
  PEER_NOTICE_DATA_PART_TYPE,
  parseAgentChunkData,
  parsePeerMessageData,
  parsePeerNoticeData,
  SubagentStreamStore,
} from "@/lib/subagent-stream"

const CHILD_A = "0b5c6f7e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"
const CHILD_B = "5f0d3c2b-8a7e-4f61-b0c9-1e2d3c4b5a69"

function chunk(
  sessionId: string,
  eventId: string,
  index: number,
  value: UIMessageChunk
): AgentChunkData {
  return { session_id: sessionId, event_id: eventId, index, chunk: value }
}

function textChunks(sessionId: string, eventId: string, text: string) {
  return [
    chunk(sessionId, eventId, 0, { type: "text-start", id: `${eventId}:0` }),
    chunk(sessionId, eventId, 1, {
      type: "text-delta",
      id: `${eventId}:0`,
      delta: text,
    }),
  ]
}

function messageText(message: UIMessage | undefined): string {
  return (message?.parts ?? [])
    .map((part) => (part.type === "text" ? part.text : ""))
    .join("")
}

async function waitForText(
  store: SubagentStreamStore,
  sessionId: string,
  expected: string
): Promise<UIMessage | undefined> {
  for (let attempt = 0; attempt < 50; attempt++) {
    const message = store.getMessage(sessionId)
    if (messageText(message) === expected) {
      return message
    }
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
  return store.getMessage(sessionId)
}

describe("SubagentStreamStore", () => {
  it("builds a child message and ignores replayed chunks", async () => {
    const store = new SubagentStreamStore()
    const start = chunk(CHILD_A, "e1", 0, {
      type: "start",
      messageId: CHILD_A,
    })
    const [textStart, firstDelta] = textChunks(CHILD_A, "e2", "hello")
    const secondDelta = chunk(CHILD_A, "e3", 0, {
      type: "text-delta",
      id: "e2:0",
      delta: " world",
    })

    for (const data of [start, textStart, firstDelta]) {
      store.ingest(data)
    }
    // A reconnect replays the turn from the start before new chunks arrive.
    for (const data of [start, textStart, firstDelta, secondDelta]) {
      store.ingest(data)
    }

    const message = await waitForText(store, CHILD_A, "hello world")
    expect(message?.id).toBe(CHILD_A)
    expect(message?.role).toBe("assistant")
    expect(messageText(message)).toBe("hello world")
  })

  it("keeps child sessions isolated", async () => {
    const store = new SubagentStreamStore()
    const listener = jest.fn()
    const unsubscribe = store.subscribe(CHILD_B, listener)

    for (const data of [
      chunk(CHILD_A, "a0", 0, { type: "start", messageId: CHILD_A }),
      chunk(CHILD_B, "b0", 0, { type: "start", messageId: CHILD_B }),
      ...textChunks(CHILD_A, "a1", "alpha"),
      ...textChunks(CHILD_B, "b1", "beta"),
    ]) {
      store.ingest(data)
    }

    expect(messageText(await waitForText(store, CHILD_A, "alpha"))).toBe(
      "alpha"
    )
    expect(messageText(await waitForText(store, CHILD_B, "beta"))).toBe("beta")
    expect(listener).toHaveBeenCalled()
    unsubscribe()
  })

  it("drains completed readers and releases snapshots after history adoption", async () => {
    const store = new SubagentStreamStore()
    const listener = jest.fn()
    const unsubscribe = store.subscribe(CHILD_A, listener)
    const chunks = [
      chunk(CHILD_A, "e0", 0, { type: "start", messageId: CHILD_A }),
      ...textChunks(CHILD_A, "e1", "complete reply"),
    ]
    for (const data of chunks) store.ingest(data)

    // Completion waits for queued chunks, even though there is no child finish.
    await store.complete()
    expect(messageText(store.getMessage(CHILD_A))).toBe("complete reply")
    store.release(CHILD_A)
    expect(store.getMessage(CHILD_A)).toBeUndefined()

    // A parent reconnect cannot resurrect a child already replaced by history.
    listener.mockClear()
    for (const data of chunks) store.ingest(data)
    expect(store.getMessage(CHILD_A)).toBeUndefined()
    expect(listener).not.toHaveBeenCalled()
    await store.complete()

    // The next turn can use the store, with mounted subscribers still attached.
    for (const data of chunks) store.ingest(data)
    await store.complete()
    expect(messageText(store.getMessage(CHILD_A))).toBe("complete reply")
    expect(listener).toHaveBeenCalled()
    unsubscribe()
    expect(store.getMessage(CHILD_A)).toBeUndefined()
  })

  it("evicts completed children that have no subscribers", async () => {
    const store = new SubagentStreamStore()
    for (const data of textChunks(CHILD_A, "e1", "complete reply")) {
      store.ingest(data)
    }
    await store.complete()
    expect(store.getMessage(CHILD_A)).toBeUndefined()
  })

  it("does not publish queued updates after disposal", async () => {
    const store = new SubagentStreamStore()
    const listener = jest.fn()
    const unsubscribe = store.subscribe(CHILD_A, listener)
    for (const data of textChunks(CHILD_A, "e1", "old reply"))
      store.ingest(data)
    store.dispose()
    listener.mockClear()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(store.getMessage(CHILD_A)).toBeUndefined()
    expect(listener).not.toHaveBeenCalled()
    // StrictMode may dispose and reuse the same store on its initial mount.
    for (const data of textChunks(CHILD_A, "e2", "new reply"))
      store.ingest(data)
    await store.complete()
    expect(messageText(store.getMessage(CHILD_A))).toBe("new reply")
    unsubscribe()
  })
})

describe("parseAgentChunkData", () => {
  it("accepts the wire payload and rejects malformed data", () => {
    const valid = {
      session_id: CHILD_A,
      event_id: "e1",
      index: 0,
      chunk: { type: "start", messageId: CHILD_A },
    }
    expect(parseAgentChunkData(valid)).toEqual(valid)
    expect(parseAgentChunkData({ ...valid, index: "0" })).toBeNull()
    expect(parseAgentChunkData({ ...valid, chunk: {} })).toBeNull()
    expect(parseAgentChunkData(null)).toBeNull()
  })
})

describe("getSubagentSessionId", () => {
  it("finds the child session id in live and persisted outputs", () => {
    expect(
      getSubagentSessionId({ session_id: CHILD_A, status: "running" })
    ).toBe(CHILD_A)
    expect(getSubagentSessionId(JSON.stringify({ session_id: CHILD_A }))).toBe(
      CHILD_A
    )
    expect(
      getSubagentSessionId([
        { type: "text", text: JSON.stringify({ session_id: CHILD_A }) },
      ])
    ).toBe(CHILD_A)
    expect(
      getSubagentSessionId({ errorText: { session_id: CHILD_A, error: "x" } })
    ).toBe(CHILD_A)
    expect(getSubagentSessionId(`{'session_id': '${CHILD_A}'}`)).toBe(CHILD_A)
    expect(getSubagentSessionId({ session_id: "not-a-uuid" })).toBeNull()
    expect(getSubagentSessionId(undefined)).toBeNull()
  })
})

describe("peer stream helpers and grouping", () => {
  it("parses optional peer tag on agent chunk payloads", () => {
    const base = {
      session_id: CHILD_A,
      event_id: "e1",
      index: 0,
      chunk: { type: "start", messageId: CHILD_A },
    }
    expect(parseAgentChunkData({ ...base, peer: "researcher" })).toEqual({
      ...base,
      peer: "researcher",
    })
    expect(parseAgentChunkData({ ...base, peer: "" })).toEqual(base)
    expect(parseAgentChunkData({ ...base, peer: 123 })).toEqual(base)
  })

  it("tracks peer sessions in SubagentStreamStore separately from subagents", async () => {
    const store = new SubagentStreamStore()
    const peerListener = jest.fn()
    const unsub = store.subscribePeers(peerListener)

    // Non-peer subagent chunk does not appear in peer sessions.
    store.ingest(chunk(CHILD_A, "a0", 0, { type: "start", messageId: CHILD_A }))
    expect(store.getPeerSessions()).toEqual([])
    expect(store.getPeerName(CHILD_A)).toBeUndefined()
    expect(peerListener).not.toHaveBeenCalled()

    // Peer-tagged chunk registers the peer session and notifies peer subscribers.
    store.ingest({
      ...chunk(CHILD_B, "b0", 0, { type: "start", messageId: CHILD_B }),
      peer: "analyst",
    })
    expect(store.getPeerName(CHILD_B)).toBe("analyst")
    expect(store.getPeerSessions()).toEqual([
      { sessionId: CHILD_B, peer: "analyst", message: undefined },
    ])
    expect(peerListener).toHaveBeenCalledTimes(1)

    // Referentially stable snapshot when unchanged.
    const snap1 = store.getPeerSessions()
    const snap2 = store.getPeerSessions()
    expect(snap1).toBe(snap2)

    await store.complete()
    unsub()
    store.dispose()
  })

  it("parses peer_spawn, peer-message, and peer-notice payloads", () => {
    expect(
      getPeerSpawnInfo({
        session_id: CHILD_A,
        peer: "analyst",
        alias: "Triage",
        status: "running",
      })
    ).toEqual({
      sessionId: CHILD_A,
      peer: "analyst",
      alias: "Triage",
      status: "running",
    })

    expect(
      parsePeerMessageData({
        from_peer: "root",
        session_id: CHILD_A,
        hop: 1,
        text: "Run triage",
      })
    ).toEqual({
      from_peer: "root",
      session_id: CHILD_A,
      hop: 1,
      text: "Run triage",
    })
    expect(parsePeerMessageData({ from_peer: "root" })).toBeNull()

    expect(
      parsePeerNoticeData({
        peer: "analyst",
        session_id: CHILD_A,
        status: "completed",
        chars: 120,
        excerpt: "Done",
      })
    ).toEqual({
      peer: "analyst",
      session_id: CHILD_A,
      status: "completed",
      submission_id: null,
      chars: 120,
      excerpt: "Done",
      reason: null,
    })
    expect(parsePeerNoticeData({ peer: "" })).toBeNull()
  })

  it("groups spawned, noticed, and unanchored live peers deduplicated by sessionId", () => {
    const messages: UIMessage[] = [
      {
        id: "m1",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_spawn",
            toolCallId: "call_1",
            state: "output-available",
            input: { name: "analyst", task: "Inspect alerts" },
            output: { session_id: CHILD_A, peer: "analyst", status: "running" },
          } as never,
        ],
      },
      {
        id: "m2",
        role: "system",
        parts: [
          {
            type: PEER_NOTICE_DATA_PART_TYPE,
            data: {
              peer: "analyst",
              session_id: CHILD_A,
              status: "completed",
            },
          } as never,
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: {
              from_peer: "reviewer",
              session_id: CHILD_B,
              text: "Second opinion ready",
            },
          } as never,
        ],
      },
    ]

    const peers = collectTurnPeers(messages, [
      { sessionId: CHILD_B, peer: "reviewer", message: undefined },
    ])

    expect(peers).toHaveLength(2)
    expect(peers[0]).toMatchObject({
      sessionId: CHILD_A,
      peer: "analyst",
      task: "Inspect alerts",
      status: "completed",
      isLive: false,
    })
    expect(peers[1]).toMatchObject({
      sessionId: CHILD_B,
      peer: "reviewer",
      isLive: true,
    })
  })
})
