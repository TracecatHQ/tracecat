/**
 * @jest-environment node
 */
import type { UIMessage, UIMessageChunk } from "ai"
import { countLiveMessagesBaseline } from "@/lib/peer-reconciliation"
import {
  type AgentChunkData,
  collectTurnPeers,
  countAssistantTextEntries,
  countHistoryBaseline,
  getPeerSpawnInfo,
  getSubagentSessionId,
  hasUncheckpointedLiveParts,
  mergePersistedAndLiveMessages,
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
      {
        sessionId: CHILD_B,
        peer: "analyst",
        generation: 2,
        closed: false,
        message: undefined,
      },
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
      {
        sessionId: CHILD_B,
        peer: "reviewer",
        generation: 3,
        closed: false,
        message: undefined,
      },
    ])

    expect(peers).toHaveLength(2)
    expect(peers[0]).toMatchObject({
      sessionId: CHILD_A,
      peer: "analyst",
      task: "Inspect alerts",
      status: "completed",
      isLive: false,
    })
    expect(peers[0]?.liveGeneration).toBeUndefined()
    expect(peers[1]).toMatchObject({
      sessionId: CHILD_B,
      peer: "reviewer",
      isLive: true,
      liveGeneration: 3,
    })
  })

  it("streams a persistent peer's next turn after release while still dropping old replays", async () => {
    const store = new SubagentStreamStore()
    const unsub = store.subscribe(CHILD_A, jest.fn())
    const turn1 = [
      {
        ...chunk(CHILD_A, "t1-0", 0, { type: "start", messageId: CHILD_A }),
        peer: "analyst",
      },
      ...textChunks(CHILD_A, "t1-1", "Turn 1 reply").map((c) => ({
        ...c,
        peer: "analyst",
      })),
    ]
    for (const data of turn1) store.ingest(data)
    await store.complete()
    expect(messageText(store.getMessage(CHILD_A))).toBe("Turn 1 reply")

    // History adoption releases Turn 1 AFTER complete().
    store.release(CHILD_A)
    expect(store.getMessage(CHILD_A)).toBeUndefined()
    expect(store.getPeerSessions()).toEqual([])

    // Replaying Turn 1 chunks stays suppressed.
    for (const data of turn1) store.ingest(data)
    expect(store.getMessage(CHILD_A)).toBeUndefined()

    // Turn 2 wakes the same persistent peer with fresh event IDs (no second complete() yet).
    const turn2 = [
      {
        ...chunk(CHILD_A, "t2-0", 0, { type: "start", messageId: CHILD_A }),
        peer: "analyst",
      },
      ...textChunks(CHILD_A, "t2-1", "Turn 2 reply").map((c) => ({
        ...c,
        peer: "analyst",
      })),
    ]
    for (const data of turn2) store.ingest(data)

    const message = await waitForText(store, CHILD_A, "Turn 2 reply")
    expect(messageText(message)).toBe("Turn 2 reply")
    expect(store.getPeerSessions()).toEqual([
      {
        sessionId: CHILD_A,
        peer: "analyst",
        generation: 2,
        closed: false,
        message,
      },
    ])
    unsub()
    store.dispose()
  })

  it("deduplicates already-checkpointed parts when overlaying live peer messages", () => {
    const persisted: UIMessage[] = [
      {
        id: "p1",
        role: "assistant",
        parts: [{ type: "text", text: "Turn 1 reply" }],
      },
      {
        id: "pm",
        role: "system",
        parts: [
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: { from_peer: "root", text: "Check again" },
          } as never,
        ],
      },
      {
        id: "p2",
        role: "assistant",
        parts: [
          {
            type: "tool-bash",
            toolCallId: "call-2",
            state: "output-available",
            input: { command: "ls" },
            output: "ok",
          } as never,
          { type: "text", text: "Follow-up answer" },
        ],
      },
    ]

    const replayedLive: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          { type: "step-start" },
          {
            type: "tool-bash",
            toolCallId: "call-2",
            state: "output-available",
            input: { command: "ls" },
            output: "ok",
          } as never,
          { type: "text", text: "Follow-up answer" },
        ],
      },
    ]

    expect(mergePersistedAndLiveMessages(persisted, replayedLive)).toEqual(
      persisted
    )

    // Uncheckpointed follow-up parts stay visible.
    const freshLive: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          {
            type: "tool-bash",
            toolCallId: "call-3",
            state: "input-available",
            input: { command: "pwd" },
          } as never,
          { type: "text", text: "Brand new progress" },
        ],
      },
    ]
    const merged = mergePersistedAndLiveMessages(persisted, freshLive)
    expect(merged).toHaveLength(4)
    expect(merged[3]?.parts).toHaveLength(2)
  })

  it("supersedes persisted pending tool calls and approvals when live terminal output arrives", () => {
    const persisted: UIMessage[] = [
      {
        id: "p-pending",
        role: "assistant",
        parts: [
          {
            type: "tool-bash",
            toolCallId: "call-approval",
            state: "input-available",
            input: { command: "rm -rf /tmp/test" },
          } as never,
          {
            type: "data-approval-request",
            data: [
              {
                tool_call_id: "call-approval",
                tool_name: "bash",
                args: { command: "rm -rf /tmp/test" },
              },
            ],
          } as never,
        ],
      },
    ]

    const liveCompleted: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          {
            type: "tool-bash",
            toolCallId: "call-approval",
            state: "output-available",
            output: "deleted",
          } as never,
          { type: "text", text: "Cleanup complete" },
        ],
      },
    ]

    const merged = mergePersistedAndLiveMessages(persisted, liveCompleted)
    const allParts = merged.flatMap((m) => m.parts)
    const toolParts = allParts.filter(
      (p) => "toolCallId" in p && p.toolCallId === "call-approval"
    )
    expect(toolParts).toHaveLength(1)
    expect(toolParts[0]).toMatchObject({
      state: "output-available",
      input: { command: "rm -rf /tmp/test" },
      output: "deleted",
    })
    expect(allParts.some((p) => p.type === "data-approval-request")).toBe(false)
    expect(allParts).toContainEqual({
      type: "text",
      text: "Cleanup complete",
    })
  })

  it("removes transformed-persisted approval cards when live terminal tool output arrives", () => {
    // After `transformMessages`, only `data-approval-request` remains (the pending
    // `tool-*` part was already hidden by the transformer).
    const transformedPersisted: UIMessage[] = [
      {
        id: "p-approval-only",
        role: "assistant",
        parts: [
          {
            type: "data-approval-request",
            data: [
              {
                tool_call_id: "call-approval",
                tool_name: "bash",
                args: { command: "rm -rf /tmp/test" },
              },
            ],
          } as never,
        ],
      },
    ]
    const liveCompleted: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          {
            type: "tool-bash",
            toolCallId: "call-approval",
            state: "output-available",
            output: "deleted",
          } as never,
        ],
      },
    ]

    const merged = mergePersistedAndLiveMessages(
      transformedPersisted,
      liveCompleted
    )
    const allParts = merged.flatMap((m) => m.parts)
    expect(allParts.some((p) => p.type === "data-approval-request")).toBe(false)
    expect(allParts).toEqual([
      expect.objectContaining({
        toolCallId: "call-approval",
        state: "output-available",
        input: { command: "rm -rf /tmp/test" },
        output: "deleted",
      }),
    ])
  })

  it("deduplicates multiple checkpointed submissions separated by peer-message rows", () => {
    const persisted: UIMessage[] = [
      {
        id: "sub-1",
        role: "assistant",
        parts: [{ type: "text", text: "First answer" }],
      },
      {
        id: "pm-2",
        role: "system",
        parts: [
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: { from_peer: "root", text: "Follow up" },
          } as never,
        ],
      },
      {
        id: "sub-2",
        role: "assistant",
        parts: [{ type: "text", text: "Second answer" }],
      },
    ]
    const liveBoth: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          { type: "text", text: "First answer" },
          { type: "text", text: "Second answer" },
        ],
      },
    ]

    expect(mergePersistedAndLiveMessages(persisted, liveBoth)).toEqual(
      persisted
    )
    expect(hasUncheckpointedLiveParts(persisted, liveBoth)).toBe(false)
  })

  it("preserves identical repeated replies across a peer-message boundary or baseline", () => {
    const persistedWithDivider: UIMessage[] = [
      {
        id: "turn-1",
        role: "assistant",
        parts: [{ type: "text", text: "Done" }],
      },
      {
        id: "pm-next",
        role: "system",
        parts: [
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: { from_peer: "root", text: "Run next check" },
          } as never,
        ],
      },
    ]
    const liveRepeat: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [{ type: "text", text: "Done" }],
      },
    ]

    const merged = mergePersistedAndLiveMessages(
      persistedWithDivider,
      liveRepeat
    )
    expect(merged).toHaveLength(3)
    expect(hasUncheckpointedLiveParts(persistedWithDivider, liveRepeat)).toBe(
      true
    )

    // With a baseline count from the previously adopted turn, an identical reply
    // without a divider is also kept until the new turn checkpoints.
    const persistedPriorOnly: UIMessage[] = [
      {
        id: "turn-1",
        role: "assistant",
        parts: [{ type: "text", text: "Done" }],
      },
    ]
    expect(
      mergePersistedAndLiveMessages(persistedPriorOnly, liveRepeat, 1)
    ).toHaveLength(2)
    expect(hasUncheckpointedLiveParts(persistedPriorOnly, liveRepeat, 1)).toBe(
      true
    )
  })

  it("deduplicates saved compaction and cancellation markers so recovery completes", () => {
    const compactionPart = {
      type: "data-compaction",
      data: { phase: "completed", pre_tokens: 1500 },
    } as never
    const cancelledPart = {
      type: "data-cancelled",
      data: { reason: "user_cancel", tool_call_ids: ["c1"] },
    } as never
    const persisted: UIMessage[] = [
      {
        id: "p-markers",
        role: "system",
        parts: [compactionPart, cancelledPart],
      },
    ]
    const live: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [compactionPart, cancelledPart],
      },
    ]

    expect(mergePersistedAndLiveMessages(persisted, live)).toEqual(persisted)
    expect(hasUncheckpointedLiveParts(persisted, live)).toBe(false)
  })

  it("keeps text dedupe working when persisted history ends with compaction or cancellation markers", () => {
    for (const marker of [
      {
        type: "data-cancelled",
        data: { reason: "user_cancel", tool_call_ids: [] },
      },
      {
        type: "data-compaction",
        data: { phase: "completed", pre_tokens: 900 },
      },
    ]) {
      const persisted: UIMessage[] = [
        {
          id: "p-answer",
          role: "assistant",
          parts: [{ type: "text", text: "Partial work" }],
        },
        {
          id: "p-marker",
          role: "system",
          parts: [marker as never],
        },
      ]
      const live: UIMessage[] = [
        {
          id: CHILD_A,
          role: "assistant",
          parts: [{ type: "text", text: "Partial work" }, marker as never],
        },
      ]

      expect(mergePersistedAndLiveMessages(persisted, live)).toEqual(persisted)
      expect(hasUncheckpointedLiveParts(persisted, live)).toBe(false)
    }
  })

  it("keeps baseline accurate when approval resolution removes an approval message", () => {
    const pausedPersisted: UIMessage[] = [
      {
        id: "m1",
        role: "assistant",
        parts: [{ type: "text", text: "Before approval" }],
      },
      {
        id: "m2-approval",
        role: "assistant",
        parts: [
          {
            type: "data-approval-request",
            data: [{ tool_call_id: "c1", tool_name: "bash", args: {} }],
          } as never,
        ],
      },
    ]
    const baseline = countAssistantTextEntries(pausedPersisted)
    expect(baseline).toBe(1)

    // After approval completes, the approval message is removed and the new
    // answer lands at message index 1 (below the old array length of 2).
    const resolvedPersisted: UIMessage[] = [
      {
        id: "m1",
        role: "assistant",
        parts: [{ type: "text", text: "Before approval" }],
      },
      {
        id: "m3",
        role: "assistant",
        parts: [{ type: "text", text: "After approval" }],
      },
    ]
    const live: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [{ type: "text", text: "After approval" }],
      },
    ]

    expect(
      mergePersistedAndLiveMessages(resolvedPersisted, live, baseline)
    ).toEqual(resolvedPersisted)
    expect(hasUncheckpointedLiveParts(resolvedPersisted, live, baseline)).toBe(
      false
    )
  })

  it("anchors peers from peer_send tool results", () => {
    const messages: UIMessage[] = [
      {
        id: "m-send",
        role: "assistant",
        parts: [
          {
            type: "tool-peer_send",
            toolCallId: "send-1",
            state: "output-available",
            input: { peer: "analyst", message: "Check logs" },
            output: { session_id: CHILD_A, status: "sent" },
          } as never,
        ],
      },
    ]
    expect(collectTurnPeers(messages, [])).toEqual([
      expect.objectContaining({ sessionId: CHILD_A, peer: "analyst" }),
    ])
  })

  it("does not let historical cancellations or compactions suppress unrelated new markers", () => {
    const persistedOld: UIMessage[] = [
      {
        id: "old-cancel",
        role: "system",
        parts: [
          {
            type: "data-cancelled",
            data: { reason: "user_cancel", tool_call_ids: ["old-call"] },
          } as never,
          {
            type: "data-compaction",
            data: { phase: "completed", pre_tokens: 1000 },
          } as never,
        ],
      },
    ]
    const liveNew: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          {
            type: "data-cancelled",
            data: { reason: "user_cancel", tool_call_ids: ["new-call"] },
          } as never,
          {
            type: "data-compaction",
            data: { phase: "started" },
          } as never,
        ],
      },
    ]

    // Even with a cold baseline (0), distinct cancellation tool_call_ids and
    // a fresh `started` compaction are kept rather than swallowed by old markers.
    const mergedCold = mergePersistedAndLiveMessages(persistedOld, liveNew)
    expect(mergedCold).toHaveLength(2)
    expect(hasUncheckpointedLiveParts(persistedOld, liveNew)).toBe(true)

    // With a pre-turn baseline, even an identical phase/reason from a new turn
    // stays uncheckpointed until the new marker is saved.
    const baseline = countHistoryBaseline(persistedOld)
    expect(hasUncheckpointedLiveParts(persistedOld, liveNew, baseline)).toBe(
      true
    )
  })

  it("rejects non-UUID session_id values in parseAgentChunkData", () => {
    const base = {
      event_id: "e1",
      index: 0,
      chunk: { type: "start", messageId: CHILD_A },
    }
    expect(
      parseAgentChunkData({
        ...base,
        session_id: "x/../../other-endpoint",
        peer: "analyst",
      })
    ).toBeNull()
    expect(
      parseAgentChunkData({ ...base, session_id: "not-a-uuid" })
    ).toBeNull()
    expect(
      parseAgentChunkData({ ...base, session_id: `  ${CHILD_A}  ` })
    ).toEqual({
      ...base,
      session_id: CHILD_A,
    })
  })

  it("records idle persisted baselines monotonically and preserves uncheckpointed messages across overlapping generations", async () => {
    const store = new SubagentStreamStore()
    expect(store.hasBaseline(CHILD_A)).toBe(false)
    store.recordPersistedBaseline(CHILD_A, {
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.hasBaseline(CHILD_A)).toBe(true)
    expect(store.getBaseline(CHILD_A)).toEqual({
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })
    // Lower baseline cannot regress an already recorded count.
    store.recordPersistedBaseline(CHILD_A, {
      texts: 0,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.getBaseline(CHILD_A)).toEqual({
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })

    // Turn 1 streams "Done" and closes without release() (overlapping recovery).
    const unsub = store.subscribe(CHILD_A, () => undefined)
    for (const [index, chunk] of [
      { type: "start" as const, messageId: CHILD_A },
      { type: "text-start" as const, id: "t1" },
      { type: "text-delta" as const, id: "t1", delta: "Done" },
    ].entries()) {
      store.ingest({
        session_id: CHILD_A,
        event_id: "t1-e1",
        index,
        peer: "analyst",
        chunk,
      })
    }
    const gen1 = store.getGeneration(CHILD_A)
    expect(gen1).toBeDefined()
    await store.complete()

    // While live session exists, idle recordPersistedBaseline is ignored.
    store.recordPersistedBaseline(CHILD_A, {
      texts: 99,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.getBaseline(CHILD_A).texts).toBe(1)

    // Turn 2 arrives before Turn 1 releases: generation 1's snapshot stays
    // archived for older cards, and generation 2 carries Turn 1's uncheckpointed
    // message forward so Turn 1's delayed checkpoint cannot satisfy Turn 2.
    for (const [index, chunk] of [
      { type: "start" as const, messageId: CHILD_A },
      { type: "text-start" as const, id: "t2" },
      { type: "text-delta" as const, id: "t2", delta: "Done" },
    ].entries()) {
      store.ingest({
        session_id: CHILD_A,
        event_id: "t2-e1",
        index,
        peer: "analyst",
        chunk,
      })
    }
    await store.complete()

    expect(store.getBaseline(CHILD_A)).toEqual({
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.getGenerationMessages(CHILD_A, gen1 as number)).toHaveLength(1)
    const rolledMessages = store.getMessages(CHILD_A)
    expect(rolledMessages).toHaveLength(2)
    // Rolled-over generations must carry distinct message IDs for React keys.
    expect(rolledMessages[0]?.id).not.toBe(rolledMessages[1]?.id)

    const persistedThroughTurn1: UIMessage[] = [
      { id: "m0", role: "assistant", parts: [{ type: "text", text: "Done" }] },
      { id: "m1", role: "assistant", parts: [{ type: "text", text: "Done" }] },
    ]
    expect(
      hasUncheckpointedLiveParts(
        persistedThroughTurn1,
        rolledMessages,
        store.getBaseline(CHILD_A)
      )
    ).toBe(true)

    // Releasing generation 1 clears only its archive without touching gen 2.
    store.release(CHILD_A, { expectedGeneration: gen1 })
    expect(store.getGenerationMessages(CHILD_A, gen1 as number)).toEqual([])
    expect(store.getMessages(CHILD_A)).toHaveLength(2)

    unsub()
    store.dispose()
  })

  it("invalidates stale baselines and advances floor when an unobserved peer turn completes", async () => {
    const store = new SubagentStreamStore()
    store.recordPersistedBaseline(CHILD_A, {
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.hasBaseline(CHILD_A)).toBe(true)

    // Turn 2 runs while the peer card is collapsed (no subscribers).
    for (const [index, chunk] of [
      { type: "start" as const, messageId: CHILD_A },
      { type: "text-start" as const, id: "unobs-t2" },
      { type: "text-delta" as const, id: "unobs-t2", delta: "Done" },
    ].entries()) {
      store.ingest({
        session_id: CHILD_A,
        event_id: "unobs-e1",
        index,
        peer: "analyst",
        chunk,
      })
    }
    await store.complete()

    // Unobserved session was dropped; `hasBaseline` must be false so the next
    // send refreshes from the server, while the floor prevents regression to 1.
    expect(store.hasBaseline(CHILD_A)).toBe(false)
    expect(store.getBaseline(CHILD_A).texts).toBe(2)

    // While a pre-turn fetch still sees a lagged server (1 text < floor 2),
    // `hasBaseline` stays false and the floor remains active at 2.
    store.recordPersistedBaseline(CHILD_A, {
      texts: 1,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.hasBaseline(CHILD_A)).toBe(false)
    expect(store.getBaseline(CHILD_A).texts).toBe(2)

    // Once persisted catches up to the unobserved snapshot and clears it,
    // baseline adopts and clears the unobserved floor.
    store.clearUnobservedSnapshot(CHILD_A)
    store.recordPersistedBaseline(CHILD_A, {
      texts: 2,
      compactions: 0,
      cancellations: 0,
    })
    expect(store.hasBaseline(CHILD_A)).toBe(true)
    expect(store.getUnobservedFloor(CHILD_A)).toBeUndefined()
    expect(store.getBaseline(CHILD_A).texts).toBe(2)

    store.dispose()
  })

  it("drops a stale live approval card when persisted history already has a terminal tool result", () => {
    const persistedCompleted: UIMessage[] = [
      {
        id: "saved-tool-done",
        role: "assistant",
        parts: [
          {
            type: "tool-run_query",
            toolCallId: "call-approved-elsewhere",
            state: "output-available",
            input: { q: "select 1" },
            output: { rows: 1 },
          } as never,
        ],
      },
    ]
    const livePendingApproval: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          {
            type: "data-approval-request",
            data: [
              {
                tool_call_id: "call-approved-elsewhere",
                tool_name: "run_query",
                args: { q: "select 1" },
                status: "pending",
              },
            ],
          } as never,
        ],
      },
    ]

    const merged = mergePersistedAndLiveMessages(
      persistedCompleted,
      livePendingApproval
    )
    expect(merged).toHaveLength(1)
    expect(merged.flatMap((m) => m.parts.map((p) => p.type))).toEqual([
      "tool-run_query",
    ])
    expect(
      hasUncheckpointedLiveParts(persistedCompleted, livePendingApproval)
    ).toBe(false)
  })

  it("parses optional stream_time_ms and uses server timestamps to separate prior-turn persisted history", () => {
    const base = {
      session_id: CHILD_A,
      event_id: "e-ts",
      index: 0,
      chunk: { type: "start", messageId: CHILD_A },
      peer: "analyst",
    }
    expect(
      parseAgentChunkData({ ...base, stream_time_ms: 1765324810000 })
    ).toEqual({
      ...base,
      stream_time_ms: 1765324810000,
    })
    expect(parseAgentChunkData({ ...base, stream_time_ms: -5 })).toEqual(base)
    expect(parseAgentChunkData({ ...base, stream_time_ms: "123" })).toEqual(
      base
    )

    // Prior turn saved 2 replies before T2 (1765324810000); Turn 2 repeats "Done".
    const persistedTwoPrior: UIMessage[] = [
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
    ]
    const turn2StartMs = Date.parse("2025-12-10T00:00:10.000Z")
    const liveDone: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [{ type: "text", text: "Done" }],
      },
    ]
    expect(
      hasUncheckpointedLiveParts(
        persistedTwoPrior,
        liveDone,
        undefined,
        turn2StartMs
      )
    ).toBe(true)
    expect(
      mergePersistedAndLiveMessages(
        persistedTwoPrior,
        liveDone,
        undefined,
        turn2StartMs
      ).flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Earlier reply", "Done", "Done"])

    // Prior turn had 0 texts (tool only), Turn 2's first text already checkpointed at >= turn2StartMs.
    const persistedToolThenReply: UIMessage[] = [
      {
        id: "m-tool",
        role: "assistant",
        metadata: { created_at: "2025-12-10T00:00:01.000Z" },
        parts: [
          {
            type: "tool-run_query",
            toolCallId: "t1",
            state: "output-available",
            input: {},
            output: { ok: true },
          } as never,
        ],
      },
      {
        id: "m-reply",
        role: "assistant",
        metadata: { created_at: "2025-12-10T00:00:11.000Z" },
        parts: [{ type: "text", text: "First text reply" }],
      },
    ]
    const liveFirstText: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [{ type: "text", text: "First text reply" }],
      },
    ]
    expect(
      hasUncheckpointedLiveParts(
        persistedToolThenReply,
        liveFirstText,
        undefined,
        turn2StartMs
      )
    ).toBe(false)
    expect(
      mergePersistedAndLiveMessages(
        persistedToolThenReply,
        liveFirstText,
        undefined,
        turn2StartMs
      ).flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["First text reply"])
  })

  it("matches longest repeating-prefix overlap in linear time and counts all live compaction phases consistently", () => {
    const persisted: UIMessage[] = [
      { id: "p1", role: "assistant", parts: [{ type: "text", text: "A" }] },
      { id: "p2", role: "assistant", parts: [{ type: "text", text: "A" }] },
      {
        id: "p3",
        role: "assistant",
        parts: [{ type: "text", text: "A_full" }],
      },
    ]
    const live: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          { type: "text", text: "A" },
          { type: "text", text: "A" },
          { type: "text", text: "A_" },
          { type: "text", text: "Tail" },
        ],
      },
    ]
    const merged = mergePersistedAndLiveMessages(persisted, live)
    expect(
      merged.flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["A", "A", "A_full", "Tail"])

    // Fallback path when longest prefix fails tail match: ["A", "A", "X"] vs ["A", "A", "A"] -> overlap 2.
    const persistedAllA: UIMessage[] = [
      { id: "p1", role: "assistant", parts: [{ type: "text", text: "A" }] },
      { id: "p2", role: "assistant", parts: [{ type: "text", text: "A" }] },
      { id: "p3", role: "assistant", parts: [{ type: "text", text: "A" }] },
    ]
    const liveWithMismatch: UIMessage[] = [
      {
        id: CHILD_A,
        role: "assistant",
        parts: [
          { type: "text", text: "A" },
          { type: "text", text: "A" },
          { type: "text", text: "X" },
        ],
      },
    ]
    expect(
      mergePersistedAndLiveMessages(persistedAllA, liveWithMismatch).flatMap(
        (m) => m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["A", "A", "A", "X"])

    // countLiveMessagesBaseline counts any non-null compaction phase consistently with countHistoryBaseline.
    expect(
      countLiveMessagesBaseline([
        {
          id: CHILD_A,
          role: "assistant",
          parts: [
            { type: "data-compaction", data: { phase: "starting" } } as never,
          ],
        },
      ])
    ).toEqual({ texts: 0, compactions: 1, cancellations: 0 })
  })

  it("matches an archived older generation against its persisted window when later turns have already saved", () => {
    const persisted: UIMessage[] = [
      {
        id: "m0",
        role: "assistant",
        metadata: { created_at: "2025-12-10T00:00:01.000Z" },
        parts: [{ type: "text", text: "Earlier" }],
      },
      {
        id: "m1",
        role: "assistant",
        metadata: { created_at: "2025-12-10T00:00:10.000Z" },
        parts: [{ type: "text", text: "First response" }],
      },
      {
        id: "m2",
        role: "assistant",
        metadata: { created_at: "2025-12-10T00:00:20.000Z" },
        parts: [{ type: "text", text: "Second response" }],
      },
    ]
    const olderGenerationLive: UIMessage[] = [
      {
        id: `${CHILD_A}:gen:1`,
        role: "assistant",
        parts: [{ type: "text", text: "First response" }],
      },
    ]
    const baseline = { texts: 1, compactions: 0, cancellations: 0 }
    expect(
      hasUncheckpointedLiveParts(persisted, olderGenerationLive, baseline)
    ).toBe(false)
    expect(
      mergePersistedAndLiveMessages(
        persisted,
        olderGenerationLive,
        baseline
      ).flatMap((m) =>
        m.parts.flatMap((p) => (p.type === "text" ? [p.text] : []))
      )
    ).toEqual(["Earlier", "First response", "Second response"])

    // Also works when a later turn has written a trailing peer-message divider after gen 1 started.
    const persistedWithLaterDivider: UIMessage[] = [
      persisted[0],
      persisted[1],
      {
        id: "div-2",
        role: "system",
        metadata: { created_at: "2025-12-10T00:00:19.000Z" },
        parts: [
          {
            type: PEER_MESSAGE_DATA_PART_TYPE,
            data: { from_peer: "root", session_id: null, hop: 1, text: "Next" },
          } as never,
        ],
      },
    ]
    expect(
      hasUncheckpointedLiveParts(
        persistedWithLaterDivider,
        olderGenerationLive,
        baseline,
        Date.parse("2025-12-10T00:00:09.000Z")
      )
    ).toBe(false)
  })
})
