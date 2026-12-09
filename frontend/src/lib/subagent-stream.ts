import {
  getToolName,
  isToolUIPart,
  readUIMessageStream,
  type UIMessage,
  type UIMessageChunk,
} from "ai"

/** Tool name the agent runtime uses to run a configured child agent. */
export const SUBAGENT_TOOL_NAME = "subagent"

/** Tool names for persistent in-tree peer agents. */
export const PEER_SPAWN_TOOL_NAME = "peer_spawn"
export const PEER_SEND_TOOL_NAME = "peer_send"
export const PEER_OUTPUT_TOOL_NAME = "peer_output"
export const PEER_LIST_TOOL_NAME = "peer_list"

/** Transient data part carrying one child session's UI message chunk. */
export const AGENT_CHUNK_DATA_PART_TYPE = "data-agent-chunk"

/** Persisted data part for an agent-to-agent peer message (never `role: user`). */
export const PEER_MESSAGE_DATA_PART_TYPE = "data-peer-message"

/** Persisted data part for a collapsed agent peer completion notice. */
export const PEER_NOTICE_DATA_PART_TYPE = "data-peer-notice"

/**
 * Payload of a `data-agent-chunk` part. `(event_id, index)` identifies the
 * chunk: stream reconnects replay the turn from the start and repeat keys.
 */
export type AgentChunkData = {
  session_id: string
  event_id: string
  index: number
  chunk: UIMessageChunk
  /** Persistent peer name when this child session is an in-tree peer. */
  peer?: string
}

/** Payload of a `data-peer-message` part. */
export type PeerMessageData = {
  from_peer: string
  session_id: string | null
  hop: number | null
  text: string
}

/** Payload of a `data-peer-notice` part. */
export type PeerNoticeData = {
  peer: string
  session_id: string | null
  status: string
  submission_id: number | null
  chars: number | null
  excerpt: string | null
  reason: string | null
}

/** Structured peer metadata extracted from a `peer_spawn` tool result. */
export type PeerSpawnInfo = {
  sessionId: string
  peer: string
  alias: string | null
  status: string | null
}

/** Snapshot of one live peer session tracked in {@link SubagentStreamStore}. */
export type PeerSessionSnapshot = {
  sessionId: string
  peer: string
  message: UIMessage | undefined
}

/** Peer thread rendered under an agent turn. */
export type PeerThreadDescriptor = {
  sessionId: string
  peer: string
  alias: string | null
  task: string | null
  status: string | null
  isLive: boolean
}

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const EMBEDDED_SESSION_ID_PATTERN =
  /session_id["']?\s*[:=]\s*["']([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})["']/i
const MAX_SESSION_ID_SEARCH_DEPTH = 4

/** Validate the payload of a `data-agent-chunk` part. */
export function parseAgentChunkData(data: unknown): AgentChunkData | null {
  if (!data || typeof data !== "object") {
    return null
  }
  const { session_id, event_id, index, chunk, peer } = data as Record<
    string,
    unknown
  >
  if (
    typeof session_id !== "string" ||
    !UUID_PATTERN.test(session_id.trim()) ||
    typeof event_id !== "string" ||
    typeof index !== "number" ||
    !chunk ||
    typeof chunk !== "object" ||
    typeof (chunk as { type?: unknown }).type !== "string"
  ) {
    return null
  }
  const parsed: AgentChunkData = {
    session_id: session_id.trim(),
    event_id,
    index,
    chunk: chunk as UIMessageChunk,
  }
  if (typeof peer === "string" && peer.trim()) {
    parsed.peer = peer.trim()
  }
  return parsed
}

/** Validate the payload of a `data-peer-message` part. */
export function parsePeerMessageData(data: unknown): PeerMessageData | null {
  if (!data || typeof data !== "object") {
    return null
  }
  const record = data as Record<string, unknown>
  if (typeof record.text !== "string") {
    return null
  }
  return {
    from_peer:
      typeof record.from_peer === "string" && record.from_peer.trim()
        ? record.from_peer.trim()
        : "peer",
    session_id:
      typeof record.session_id === "string" &&
      UUID_PATTERN.test(record.session_id)
        ? record.session_id
        : null,
    hop: typeof record.hop === "number" ? record.hop : null,
    text: record.text,
  }
}

/** Validate the payload of a `data-peer-notice` part. */
export function parsePeerNoticeData(data: unknown): PeerNoticeData | null {
  if (!data || typeof data !== "object") {
    return null
  }
  const record = data as Record<string, unknown>
  if (typeof record.peer !== "string" || !record.peer.trim()) {
    return null
  }
  return {
    peer: record.peer.trim(),
    session_id:
      typeof record.session_id === "string" &&
      UUID_PATTERN.test(record.session_id)
        ? record.session_id
        : null,
    status:
      typeof record.status === "string" && record.status.trim()
        ? record.status.trim()
        : "unknown",
    submission_id:
      typeof record.submission_id === "number" ? record.submission_id : null,
    chars: typeof record.chars === "number" ? record.chars : null,
    excerpt: typeof record.excerpt === "string" ? record.excerpt : null,
    reason: typeof record.reason === "string" ? record.reason : null,
  }
}

/** Extract structured peer spawn metadata from a `peer_spawn` tool output. */
export function getPeerSpawnInfo(
  output: unknown,
  depth = 0
): PeerSpawnInfo | null {
  if (output == null || depth > MAX_SESSION_ID_SEARCH_DEPTH) {
    return null
  }
  if (typeof output === "string") {
    const trimmed = output.trim()
    if (!trimmed) return null
    try {
      return getPeerSpawnInfo(JSON.parse(trimmed), depth + 1)
    } catch {
      return null
    }
  }
  if (Array.isArray(output)) {
    for (const item of output) {
      const info = getPeerSpawnInfo(item, depth + 1)
      if (info) return info
    }
    return null
  }
  if (typeof output !== "object") {
    return null
  }
  const record = output as Record<string, unknown>
  if (
    typeof record.session_id === "string" &&
    UUID_PATTERN.test(record.session_id) &&
    typeof record.peer === "string" &&
    record.peer.trim()
  ) {
    return {
      sessionId: record.session_id,
      peer: record.peer.trim(),
      alias:
        typeof record.alias === "string" && record.alias.trim()
          ? record.alias.trim()
          : null,
      status:
        typeof record.status === "string" && record.status.trim()
          ? record.status.trim()
          : null,
    }
  }
  for (const value of Object.values(record)) {
    const info = getPeerSpawnInfo(value, depth + 1)
    if (info) return info
  }
  return null
}

/**
 * Collect distinct peer threads active in one root turn, in first-seen order.
 *
 * Combines `peer_spawn` calls, persisted `data-peer-notice` / `data-peer-message`
 * parts, and (for a live turn) peer-tagged live sessions in {@link SubagentStreamStore}
 * so peers woken in follow-up turns without a `peer_spawn` still get their own thread.
 */
export function collectTurnPeers(
  messages: readonly Pick<UIMessage, "parts">[],
  livePeers: readonly PeerSessionSnapshot[]
): PeerThreadDescriptor[] {
  const byKey = new Map<string, PeerThreadDescriptor>()
  const liveByKey = new Map(
    livePeers.map((item) => [normalizeSessionId(item.sessionId), item])
  )

  function upsert(
    sessionId: string,
    patch: Partial<Omit<PeerThreadDescriptor, "sessionId">> & { peer?: string }
  ): void {
    const key = normalizeSessionId(sessionId)
    const existing = byKey.get(key)
    const live = liveByKey.get(key)
    if (existing) {
      if (patch.peer && existing.peer === "peer") existing.peer = patch.peer
      if (patch.alias && !existing.alias) existing.alias = patch.alias
      if (patch.task && !existing.task) existing.task = patch.task
      if (patch.status) existing.status = patch.status
      if (patch.isLive || live) existing.isLive = true
      return
    }
    byKey.set(key, {
      sessionId,
      peer: patch.peer ?? live?.peer ?? "peer",
      alias: patch.alias ?? null,
      task: patch.task ?? null,
      status: patch.status ?? null,
      isLive: Boolean(patch.isLive || live),
    })
  }

  for (const message of messages) {
    for (const part of message.parts) {
      if (
        isToolUIPart(part) &&
        (getToolName(part) === PEER_SPAWN_TOOL_NAME ||
          getToolName(part) === PEER_SEND_TOOL_NAME)
      ) {
        const isSpawn = getToolName(part) === PEER_SPAWN_TOOL_NAME
        const input =
          part.input && typeof part.input === "object"
            ? (part.input as Record<string, unknown>)
            : null
        const info =
          getPeerSpawnInfo(part.output) ??
          getPeerSpawnInfo("errorText" in part ? part.errorText : null)
        const sessionId =
          info?.sessionId ??
          getSubagentSessionId(part.output) ??
          getSubagentSessionId("errorText" in part ? part.errorText : null)
        if (!sessionId) continue
        const rawInputPeer = input?.name ?? input?.peer ?? input?.to
        const inputName =
          typeof rawInputPeer === "string" && rawInputPeer.trim()
            ? rawInputPeer.trim()
            : undefined
        const inputAlias =
          isSpawn && typeof input?.alias === "string" && input.alias.trim()
            ? input.alias.trim()
            : null
        const inputTask =
          isSpawn && typeof input?.task === "string" && input.task.trim()
            ? input.task.trim()
            : null
        upsert(sessionId, {
          peer: info?.peer ?? inputName ?? "peer",
          alias: info?.alias ?? inputAlias,
          task: inputTask,
          status: info?.status ?? null,
        })
        continue
      }
      if (part.type === PEER_NOTICE_DATA_PART_TYPE && "data" in part) {
        const notice = parsePeerNoticeData(part.data)
        if (notice?.session_id) {
          upsert(notice.session_id, {
            peer: notice.peer,
            status: notice.status,
          })
        }
        continue
      }
      if (part.type === PEER_MESSAGE_DATA_PART_TYPE && "data" in part) {
        const peerMsg = parsePeerMessageData(part.data)
        if (peerMsg?.session_id && peerMsg.from_peer !== "root") {
          upsert(peerMsg.session_id, { peer: peerMsg.from_peer })
        }
      }
    }
  }

  for (const live of livePeers) {
    upsert(live.sessionId, { peer: live.peer, isLive: true })
  }

  return [...byKey.values()]
}

/**
 * Find the child session id in a `subagent` tool output.
 *
 * Live outputs carry it as `output.session_id` (preliminary and final). Error
 * outputs and persisted history can nest it inside an `errorText` object, MCP
 * text blocks, or a serialized string, so this searches a few levels deep.
 */
export function getSubagentSessionId(
  output: unknown,
  depth = 0
): string | null {
  if (output == null || depth > MAX_SESSION_ID_SEARCH_DEPTH) {
    return null
  }
  if (typeof output === "string") {
    const trimmed = output.trim()
    if (!trimmed) {
      return null
    }
    try {
      return getSubagentSessionId(JSON.parse(trimmed), depth + 1)
    } catch {
      return trimmed.match(EMBEDDED_SESSION_ID_PATTERN)?.[1] ?? null
    }
  }
  if (Array.isArray(output)) {
    for (const item of output) {
      const sessionId = getSubagentSessionId(item, depth + 1)
      if (sessionId) {
        return sessionId
      }
    }
    return null
  }
  if (typeof output !== "object") {
    return null
  }
  const record = output as Record<string, unknown>
  const direct = record.session_id
  if (typeof direct === "string" && UUID_PATTERN.test(direct)) {
    return direct
  }
  for (const value of Object.values(record)) {
    const sessionId = getSubagentSessionId(value, depth + 1)
    if (sessionId) {
      return sessionId
    }
  }
  return null
}

type SubagentSession = {
  sessionId: string
  generation: number
  baseline: HistoryBaseline
  peer?: string
  seenKeys: Set<string>
  /** Null until the first chunk arrives, and again once the reader stops. */
  controller: ReadableStreamDefaultController<UIMessageChunk> | null
  reader: Promise<void> | null
  closed: boolean
  message: UIMessage | undefined
}

function normalizeSessionId(sessionId: string): string {
  return sessionId.toLowerCase()
}

function isTerminalToolState(state: string): boolean {
  return state === "output-available" || state === "output-error"
}

type TextEntry = {
  kind: "text" | "reasoning"
  text: string
}

/** Monotonic persisted counts captured before a peer's live turn begins. */
export type HistoryBaseline = {
  texts: number
  compactions: number
  cancellations: number
}

export const EMPTY_HISTORY_BASELINE: HistoryBaseline = {
  texts: 0,
  compactions: 0,
  cancellations: 0,
}

function normalizeBaseline(
  baseline: number | HistoryBaseline
): HistoryBaseline {
  if (typeof baseline === "number") {
    return { texts: baseline, compactions: 0, cancellations: 0 }
  }
  return baseline
}

/** Return the component-wise maximum of two monotonic history baselines. */
export function maxHistoryBaseline(
  a: HistoryBaseline,
  b: HistoryBaseline
): HistoryBaseline {
  return {
    texts: Math.max(a.texts, b.texts),
    compactions: Math.max(a.compactions, b.compactions),
    cancellations: Math.max(a.cancellations, b.cancellations),
  }
}

function addHistoryBaselines(
  a: HistoryBaseline,
  b: HistoryBaseline
): HistoryBaseline {
  return {
    texts: a.texts + b.texts,
    compactions: a.compactions + b.compactions,
    cancellations: a.cancellations + b.cancellations,
  }
}

function countLiveHistoryBaseline(message: UIMessage): HistoryBaseline {
  let texts = 0
  let compactions = 0
  let cancellations = 0
  for (const part of message.parts) {
    if (
      message.role === "assistant" &&
      (part.type === "text" || part.type === "reasoning") &&
      part.text.trim()
    ) {
      texts += 1
    } else if (getCompactionPhase(part) === "completed") {
      compactions += 1
    } else if (getCancelledSignature(part) !== null) {
      cancellations += 1
    }
  }
  return { texts, compactions, cancellations }
}

/** Count monotonic persisted assistant texts and markers across messages. */
export function countHistoryBaseline(
  messages: readonly UIMessage[]
): HistoryBaseline {
  let texts = 0
  let compactions = 0
  let cancellations = 0
  for (const message of messages) {
    for (const part of message.parts) {
      if (
        message.role === "assistant" &&
        (part.type === "text" || part.type === "reasoning") &&
        part.text.trim()
      ) {
        texts += 1
      } else if (getCompactionPhase(part) !== null) {
        compactions += 1
      } else if (getCancelledSignature(part) !== null) {
        cancellations += 1
      }
    }
  }
  return { texts, compactions, cancellations }
}

/** Count non-empty assistant text and reasoning entries across messages. */
export function countAssistantTextEntries(
  messages: readonly UIMessage[]
): number {
  return countHistoryBaseline(messages).texts
}

function isPeerSubmissionDivider(message: UIMessage | undefined): boolean {
  return Boolean(
    message?.parts.some((part) => part.type === PEER_MESSAGE_DATA_PART_TYPE)
  )
}

function getCompactionPhase(part: UIMessage["parts"][number]): string | null {
  if (part.type !== "data-compaction" || !("data" in part)) return null
  const data = part.data
  if (data && typeof data === "object" && "phase" in data) {
    const phase = (data as { phase?: unknown }).phase
    if (typeof phase === "string") return phase
  }
  return "completed"
}

function getCancelledSignature(
  part: UIMessage["parts"][number]
): string | null {
  if (part.type !== "data-cancelled" || !("data" in part)) return null
  const data = part.data
  if (!data || typeof data !== "object") return "cancelled:"
  const record = data as { reason?: unknown; tool_call_ids?: unknown }
  const reason = typeof record.reason === "string" ? record.reason : ""
  const ids = Array.isArray(record.tool_call_ids)
    ? record.tool_call_ids
        .filter((id): id is string => typeof id === "string")
        .slice()
        .sort()
        .join(",")
    : ""
  return `cancelled:${reason}:${ids}`
}

type MergeLiveResult = {
  messages: UIMessage[]
  hasUncheckpointedLive: boolean
}

function mergePersistedAndLive(
  persisted: readonly UIMessage[],
  liveMessages: readonly UIMessage[],
  rawBaseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE
): MergeLiveResult {
  if (persisted.length === 0) {
    const hasContent = liveMessages.some((m) =>
      m.parts.some((p) => p.type !== "step-start")
    )
    return { messages: [...liveMessages], hasUncheckpointedLive: hasContent }
  }
  if (liveMessages.length === 0) {
    return { messages: [...persisted], hasUncheckpointedLive: false }
  }

  const baseline = normalizeBaseline(rawBaseline)
  const persistedToolState = new Map<string, "terminal" | "pending">()
  const persistedToolInput = new Map<string, unknown>()
  const persistedApprovalIds = new Set<string>()
  const allPersistedTexts: TextEntry[] = []
  const allPersistedCompactions: string[] = []
  const allPersistedCancellations: string[] = []

  for (const message of persisted) {
    for (const part of message.parts) {
      if (isToolUIPart(part)) {
        const nextState = isTerminalToolState(part.state)
          ? "terminal"
          : "pending"
        if (
          nextState === "terminal" ||
          !persistedToolState.has(part.toolCallId)
        ) {
          persistedToolState.set(part.toolCallId, nextState)
        }
        if (part.input !== undefined) {
          persistedToolInput.set(part.toolCallId, part.input)
        }
      } else if (
        part.type === "data-approval-request" &&
        "data" in part &&
        Array.isArray(part.data)
      ) {
        for (const item of part.data) {
          if (
            item &&
            typeof item === "object" &&
            typeof (item as { tool_call_id?: unknown }).tool_call_id ===
              "string"
          ) {
            const callId = (item as { tool_call_id: string }).tool_call_id
            persistedApprovalIds.add(callId)
            // `transformMessages` hides a pending tool part once its approval
            // card represents it, so record the card's `args` as fallback input.
            if (
              !persistedToolInput.has(callId) &&
              "args" in item &&
              item.args !== undefined
            ) {
              persistedToolInput.set(callId, item.args)
            }
          }
        }
      } else {
        const compactionPhase = getCompactionPhase(part)
        if (compactionPhase !== null) {
          allPersistedCompactions.push(compactionPhase)
          continue
        }
        const cancelledSig = getCancelledSignature(part)
        if (cancelledSig !== null) {
          allPersistedCancellations.push(cancelledSig)
          continue
        }
        if (message.role === "assistant") {
          if (part.type === "text" && part.text.trim()) {
            allPersistedTexts.push({
              kind: "text",
              text: part.text.trim(),
            })
          } else if (part.type === "reasoning" && part.text.trim()) {
            allPersistedTexts.push({
              kind: "reasoning",
              text: part.text.trim(),
            })
          }
        }
      }
    }
  }

  // Slice persisted assistant text/reasoning entries and markers by their
  // monotonic pre-turn counts (immune to approval-card removal and preventing
  // historical markers from suppressing unrelated new turns).
  const textStart = Math.max(
    0,
    Math.min(baseline.texts, allPersistedTexts.length)
  )
  const persistedTextSequence = allPersistedTexts.slice(textStart)
  const remainingCompactions = allPersistedCompactions.slice(
    Math.max(0, Math.min(baseline.compactions, allPersistedCompactions.length))
  )
  const remainingCancellations = allPersistedCancellations.slice(
    Math.max(
      0,
      Math.min(baseline.cancellations, allPersistedCancellations.length)
    )
  )

  // Match the longest prefix of live text/reasoning parts against the suffix
  // of persisted assistant text/reasoning parts within the current window.
  // When persisted ends with a `data-peer-message` divider (not compaction or
  // cancellation markers), reserve at least the final live entry so an
  // identical short reply like "Done" in a new submission is never swallowed.
  const liveTextSequence: TextEntry[] = []
  for (const message of liveMessages) {
    for (const part of message.parts) {
      if (part.type === "text" && part.text.trim()) {
        liveTextSequence.push({ kind: "text", text: part.text.trim() })
      } else if (part.type === "reasoning" && part.text.trim()) {
        liveTextSequence.push({ kind: "reasoning", text: part.text.trim() })
      }
    }
  }
  const endsWithDivider = isPeerSubmissionDivider(persisted.at(-1))
  const maxOverlap = Math.min(
    persistedTextSequence.length,
    endsWithDivider
      ? Math.max(0, liveTextSequence.length - 1)
      : liveTextSequence.length
  )
  let matchedLiveTextCount = 0
  for (let k = maxOverlap; k >= 1; k--) {
    let matches = true
    const persistedOffset = persistedTextSequence.length - k
    for (let j = 0; j < k; j++) {
      const pEntry = persistedTextSequence[persistedOffset + j]
      const lEntry = liveTextSequence[j]
      const matchesEntry =
        j === k - 1
          ? pEntry.text === lEntry.text || pEntry.text.startsWith(lEntry.text)
          : pEntry.text === lEntry.text
      if (!pEntry || !lEntry || pEntry.kind !== lEntry.kind || !matchesEntry) {
        matches = false
        break
      }
    }
    if (matches) {
      matchedLiveTextCount = k
      break
    }
  }

  let liveTextCursor = 0
  const supersededToolCallIds = new Set<string>()
  const dedupedLive: UIMessage[] = []
  for (const message of liveMessages) {
    const remainingParts: UIMessage["parts"] = []
    for (const part of message.parts) {
      if (isToolUIPart(part)) {
        const existingState = persistedToolState.get(part.toolCallId)
        const hasPendingApproval = persistedApprovalIds.has(part.toolCallId)
        if (existingState === "terminal") continue
        if (existingState === "pending" || hasPendingApproval) {
          if (!isTerminalToolState(part.state)) continue
          supersededToolCallIds.add(part.toolCallId)
          const savedInput = persistedToolInput.get(part.toolCallId)
          if (part.input === undefined && savedInput !== undefined) {
            remainingParts.push({ ...part, input: savedInput })
          } else {
            remainingParts.push(part)
          }
          continue
        }
        remainingParts.push(part)
        continue
      }
      if (
        part.type === "data-approval-request" &&
        "data" in part &&
        Array.isArray(part.data)
      ) {
        const remainingCards = part.data.filter(
          (item) =>
            !(
              item &&
              typeof item === "object" &&
              typeof (item as { tool_call_id?: unknown }).tool_call_id ===
                "string" &&
              persistedApprovalIds.has(
                (item as { tool_call_id: string }).tool_call_id
              )
            )
        )
        if (remainingCards.length === 0) continue
        remainingParts.push({ ...part, data: remainingCards })
        continue
      }
      const compactionPhase = getCompactionPhase(part)
      if (compactionPhase !== null) {
        const matchIdx = remainingCompactions.findIndex(
          (phase) =>
            phase === compactionPhase ||
            (baseline.compactions > 0 && phase === "completed")
        )
        if (matchIdx !== -1) {
          remainingCompactions.splice(matchIdx, 1)
          continue
        }
        remainingParts.push(part)
        continue
      }
      const cancelledSig = getCancelledSignature(part)
      if (cancelledSig !== null) {
        const matchIdx = remainingCancellations.indexOf(cancelledSig)
        if (matchIdx !== -1) {
          remainingCancellations.splice(matchIdx, 1)
          continue
        }
        remainingParts.push(part)
        continue
      }
      if (part.type === "text" || part.type === "reasoning") {
        const trimmed = part.text.trim()
        if (trimmed) {
          const skip = liveTextCursor < matchedLiveTextCount
          liveTextCursor += 1
          if (skip) continue
        }
        remainingParts.push(part)
        continue
      }
      remainingParts.push(part)
    }
    if (remainingParts.some((part) => part.type !== "step-start")) {
      dedupedLive.push({ ...message, parts: remainingParts })
    }
  }

  if (dedupedLive.length === 0) {
    return { messages: [...persisted], hasUncheckpointedLive: false }
  }
  if (supersededToolCallIds.size === 0) {
    return {
      messages: [...persisted, ...dedupedLive],
      hasUncheckpointedLive: true,
    }
  }

  // Drop persisted pending tool calls and approval cards that now have a
  // live terminal result in `dedupedLive`.
  const filteredPersisted: UIMessage[] = []
  for (const message of persisted) {
    const keptParts: UIMessage["parts"] = []
    for (const part of message.parts) {
      if (isToolUIPart(part) && supersededToolCallIds.has(part.toolCallId)) {
        continue
      }
      if (
        part.type === "data-approval-request" &&
        "data" in part &&
        Array.isArray(part.data)
      ) {
        const remainingCards = part.data.filter(
          (item) =>
            !(
              item &&
              typeof item === "object" &&
              typeof (item as { tool_call_id?: unknown }).tool_call_id ===
                "string" &&
              supersededToolCallIds.has(
                (item as { tool_call_id: string }).tool_call_id
              )
            )
        )
        if (remainingCards.length === 0) continue
        keptParts.push({ ...part, data: remainingCards })
        continue
      }
      keptParts.push(part)
    }
    if (keptParts.length > 0) {
      filteredPersisted.push({ ...message, parts: keptParts })
    }
  }
  return {
    messages: [...filteredPersisted, ...dedupedLive],
    hasUncheckpointedLive: true,
  }
}

/**
 * Append live peer chunks onto persisted history without duplicating parts
 * that were already checkpointed (for example after a reconnect replay),
 * while allowing live terminal tool outputs to supersede earlier pending calls
 * and approval cards.
 */
export function mergePersistedAndLiveMessages(
  persisted: readonly UIMessage[],
  liveMessages: readonly UIMessage[],
  baseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE
): UIMessage[] {
  return mergePersistedAndLive(persisted, liveMessages, baseline).messages
}

/**
 * Whether `liveMessages` still contains parts (or newer terminal tool results)
 * not yet reflected in `persisted`.
 */
export function hasUncheckpointedLiveParts(
  persisted: readonly UIMessage[],
  liveMessages: readonly UIMessage[],
  baseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE
): boolean {
  return mergePersistedAndLive(persisted, liveMessages, baseline)
    .hasUncheckpointedLive
}

const EMPTY_PEER_SESSIONS: readonly PeerSessionSnapshot[] = []

/**
 * Live child-session transcripts built from `data-agent-chunk` parts.
 *
 * Each child session gets its own UI message stream fed through
 * `readUIMessageStream`, so child chunks never touch the parent transcript.
 * Chunks already applied are dropped by `(event_id, index)`, which makes a
 * full replay after a reconnect a no-op.
 */
export class SubagentStreamStore {
  private readonly sessions = new Map<string, SubagentSession>()
  private readonly listeners = new Map<string, Set<() => void>>()
  private readonly peerListeners = new Set<() => void>()
  private peerSnapshot: readonly PeerSessionSnapshot[] = EMPTY_PEER_SESSIONS
  private nextGeneration = 1
  // Pre-turn persisted baselines recorded when a session's previous turn
  // adopted history, so a freshly mounted card in a later turn inherits the
  // exact prior-turn baseline without guessing from query-cache timing.
  private readonly adoptedBaselines = new Map<string, HistoryBaseline>()
  // Completed children can replay while their parent is still running. Remember
  // only the chunk keys already adopted until the turn ends, so reconnect
  // replays of those chunks stay suppressed while a persistent peer's fresh
  // follow-up chunks (new event IDs) stream normally.
  private readonly releasedKeys = new Map<string, Set<string>>()

  /** Route one child chunk into its session's stream, dropping replays. */
  ingest(data: AgentChunkData): void {
    const key = normalizeSessionId(data.session_id)
    const chunkKey = `${data.index}:${data.event_id}`
    let generationAdvanced = false
    const released = this.releasedKeys.get(key)
    if (released) {
      if (released.has(chunkKey)) return
      this.releasedKeys.delete(key)
      const reopened = this.createSession(data.session_id, released)
      this.sessions.set(key, reopened)
      generationAdvanced = true
    }
    let session = this.getOrCreateSession(data.session_id)
    if (session.seenKeys.has(chunkKey)) {
      return
    }
    if (session.closed) {
      // A brand-new event arrived after the previous run completed (e.g. a
      // persistent peer woken in a follow-up turn before release() ran).
      // Carry forward the previous generation's live output into the baseline
      // so its delayed checkpoint cannot later substitute for this new turn.
      const prevLiveBaseline = session.message
        ? countLiveHistoryBaseline(session.message)
        : EMPTY_HISTORY_BASELINE
      const nextBaseline = maxHistoryBaseline(
        this.adoptedBaselines.get(key) ?? EMPTY_HISTORY_BASELINE,
        addHistoryBaselines(session.baseline, prevLiveBaseline)
      )
      this.adoptedBaselines.set(key, nextBaseline)
      session = this.createSession(
        data.session_id,
        session.seenKeys,
        session.peer
      )
      this.sessions.set(key, session)
      generationAdvanced = true
    }
    if (data.peer && session.peer !== data.peer) {
      session.peer = data.peer
      this.refreshPeerSnapshot()
    }
    session.seenKeys.add(chunkKey)
    if (generationAdvanced) {
      this.notify(key)
    }
    if (!session.reader) {
      this.startReader(data.session_id, session)
    }
    try {
      session.controller?.enqueue(data.chunk)
    } catch (error) {
      // The reader stopped after a processing error; keep the last message.
      session.controller = null
      console.error("Failed to apply subagent stream chunk", error)
    }
  }

  /** Latest live message for a child session, if any chunks have arrived. */
  getMessage(sessionId: string): UIMessage | undefined {
    return this.sessions.get(normalizeSessionId(sessionId))?.message
  }

  /** Monotonic generation of the active live session, if any. */
  getGeneration(sessionId: string): number | undefined {
    return this.sessions.get(normalizeSessionId(sessionId))?.generation
  }

  /** Pre-turn history baseline recorded before the active live session began. */
  getBaseline(sessionId: string): HistoryBaseline {
    const key = normalizeSessionId(sessionId)
    return (
      this.sessions.get(key)?.baseline ??
      this.adoptedBaselines.get(key) ??
      EMPTY_HISTORY_BASELINE
    )
  }

  /**
   * Record a settled persisted history baseline observed while no live session
   * is active, so a follow-up turn after reopening Chat inherits prior counts.
   */
  recordPersistedBaseline(sessionId: string, baseline: HistoryBaseline): void {
    const key = normalizeSessionId(sessionId)
    if (this.sessions.has(key)) return
    const existing = this.adoptedBaselines.get(key)
    this.adoptedBaselines.set(
      key,
      existing ? maxHistoryBaseline(existing, baseline) : baseline
    )
  }

  /** Peer name recorded for a session from peer-tagged live chunks, if any. */
  getPeerName(sessionId: string): string | undefined {
    return this.sessions.get(normalizeSessionId(sessionId))?.peer
  }

  /** Snapshot of all peer-tagged sessions currently tracked in this store. */
  getPeerSessions(): readonly PeerSessionSnapshot[] {
    return this.peerSnapshot
  }

  /** Subscribe to changes in the set of peer-tagged live sessions. */
  subscribePeers(listener: () => void): () => void {
    this.peerListeners.add(listener)
    return () => {
      this.peerListeners.delete(listener)
    }
  }

  /** Subscribe to live message updates for a child session. */
  subscribe(sessionId: string, listener: () => void): () => void {
    const key = normalizeSessionId(sessionId)
    let listeners = this.listeners.get(key)
    if (!listeners) {
      listeners = new Set()
      this.listeners.set(key, listeners)
    }
    const subscribers = listeners
    subscribers.add(listener)
    return () => {
      subscribers.delete(listener)
      if (subscribers.size === 0) {
        this.listeners.delete(key)
        if (this.sessions.get(key)?.closed) this.release(key)
      }
    }
  }

  /** Drain completed readers, retaining displayed snapshots until history loads. */
  async complete(): Promise<void> {
    this.releasedKeys.clear()
    await Promise.all(
      [...this.sessions].map(async ([key, session]) => {
        this.closeReader(session)
        await session.reader
        if (!this.listeners.has(key) && this.sessions.get(key) === session) {
          session.seenKeys.clear()
          this.sessions.delete(key)
        }
      })
    )
    this.refreshPeerSnapshot()
  }

  /** Release a live snapshot after the caller has adopted persisted history. */
  release(
    sessionId: string,
    options?: {
      expectedGeneration?: number
      adoptedBaseline?: HistoryBaseline
    }
  ): void {
    const key = normalizeSessionId(sessionId)
    const session = this.sessions.get(key)
    if (!session) return
    if (
      options?.expectedGeneration !== undefined &&
      session.generation !== options.expectedGeneration
    ) {
      return
    }
    if (options?.adoptedBaseline) {
      const existing = this.adoptedBaselines.get(key)
      this.adoptedBaselines.set(
        key,
        existing
          ? maxHistoryBaseline(existing, options.adoptedBaseline)
          : options.adoptedBaseline
      )
    }
    const wasPeer = Boolean(session.peer)
    this.sessions.delete(key)
    if (session.seenKeys.size > 0) {
      const existing = this.releasedKeys.get(key)
      if (existing) {
        for (const seenKey of session.seenKeys) existing.add(seenKey)
      } else {
        this.releasedKeys.set(key, new Set(session.seenKeys))
      }
    }
    this.closeReader(session)
    session.seenKeys.clear()
    this.notify(key)
    if (wasPeer) {
      this.refreshPeerSnapshot()
    }
  }

  /** Close readers and discard snapshots when the owning chat changes or unmounts. */
  dispose(): void {
    for (const key of this.sessions.keys()) this.release(key)
    this.releasedKeys.clear()
    this.adoptedBaselines.clear()
    this.refreshPeerSnapshot()
  }

  private closeReader(session: SubagentSession): void {
    session.closed = true
    session.controller?.close()
    session.controller = null
  }

  private notify(key: string): void {
    for (const listener of this.listeners.get(key) ?? []) listener()
  }

  private refreshPeerSnapshot(): void {
    const next: PeerSessionSnapshot[] = []
    for (const session of this.sessions.values()) {
      if (session.peer) {
        next.push({
          sessionId: session.sessionId,
          peer: session.peer,
          message: session.message,
        })
      }
    }
    const resolved = next.length === 0 ? EMPTY_PEER_SESSIONS : next
    const same =
      resolved.length === this.peerSnapshot.length &&
      resolved.every(
        (item, index) =>
          item.sessionId === this.peerSnapshot[index]?.sessionId &&
          item.peer === this.peerSnapshot[index]?.peer &&
          item.message === this.peerSnapshot[index]?.message
      )
    if (same) return
    this.peerSnapshot = resolved
    for (const listener of this.peerListeners) listener()
  }

  private createSession(
    sessionId: string,
    seenKeys?: ReadonlySet<string>,
    peer?: string
  ): SubagentSession {
    const key = normalizeSessionId(sessionId)
    return {
      sessionId,
      generation: this.nextGeneration++,
      baseline: this.adoptedBaselines.get(key) ?? EMPTY_HISTORY_BASELINE,
      peer,
      seenKeys: seenKeys ? new Set(seenKeys) : new Set(),
      controller: null,
      reader: null,
      closed: false,
      message: undefined,
    }
  }

  private getOrCreateSession(sessionId: string): SubagentSession {
    const key = normalizeSessionId(sessionId)
    const existing = this.sessions.get(key)
    if (existing) {
      return existing
    }
    const session = this.createSession(sessionId)
    this.sessions.set(key, session)
    return session
  }

  private startReader(sessionId: string, session: SubagentSession): void {
    const key = normalizeSessionId(sessionId)
    const stream = new ReadableStream<UIMessageChunk>({
      start(controller) {
        session.controller = controller
      },
      cancel() {
        session.controller = null
      },
    })
    session.reader = readSession(session, stream, () => {
      // A disposed reader can finish draining after a new chat has subscribed.
      if (this.sessions.get(key) === session) {
        this.notify(key)
        if (session.peer) {
          this.refreshPeerSnapshot()
        }
      }
    })
  }
}

async function readSession(
  session: SubagentSession,
  stream: ReadableStream<UIMessageChunk>,
  onMessage: () => void
): Promise<void> {
  try {
    for await (const message of readUIMessageStream({
      stream,
      onError: (error) =>
        console.error("Failed to process subagent stream", error),
    })) {
      session.message = message
      onMessage()
    }
  } catch (error) {
    console.error("Subagent stream ended unexpectedly", error)
  } finally {
    session.controller = null
  }
}
