import {
  getToolName,
  isToolUIPart,
  readUIMessageStream,
  type UIMessage,
  type UIMessageChunk,
} from "ai"
import {
  addHistoryBaselines,
  countLiveMessagesBaseline,
  EMPTY_HISTORY_BASELINE,
  type HistoryBaseline,
  maxHistoryBaseline,
  meetsHistoryBaseline,
  PEER_MESSAGE_DATA_PART_TYPE,
} from "@/lib/peer-reconciliation"

export {
  countAssistantTextEntries,
  countBaselineBeforeTimestamp,
  countHistoryBaseline,
  EMPTY_HISTORY_BASELINE,
  type HistoryBaseline,
  hasUncheckpointedLiveParts,
  maxHistoryBaseline,
  meetsHistoryBaseline,
  mergePersistedAndLiveMessages,
  PEER_MESSAGE_DATA_PART_TYPE,
} from "@/lib/peer-reconciliation"

/** Tool name the agent runtime uses to run a configured child agent. */
export const SUBAGENT_TOOL_NAME = "subagent"

/** Tool names for persistent in-tree peer agents. */
export const PEER_SPAWN_TOOL_NAME = "peer_spawn"
export const PEER_SEND_TOOL_NAME = "peer_send"
export const PEER_OUTPUT_TOOL_NAME = "peer_output"
export const PEER_LIST_TOOL_NAME = "peer_list"

/** Transient data part carrying one child session's UI message chunk. */
export const AGENT_CHUNK_DATA_PART_TYPE = "data-agent-chunk"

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
  /** Server-assigned Redis stream timestamp (epoch ms) for peer turn ordering. */
  stream_time_ms?: number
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
  generation: number
  /** True once `complete()` closed this reader (awaiting checkpoint release). */
  closed: boolean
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
  /** Store generation active for this peer in this turn, when attached. */
  liveGeneration?: number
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
  const { session_id, event_id, index, chunk, peer, stream_time_ms } =
    data as Record<string, unknown>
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
  if (
    typeof stream_time_ms === "number" &&
    Number.isFinite(stream_time_ms) &&
    stream_time_ms > 0
  ) {
    parsed.stream_time_ms = stream_time_ms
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
    const liveActive = Boolean(live && !live.closed)
    const liveGeneration = patch.liveGeneration ?? live?.generation
    if (existing) {
      if (patch.peer && existing.peer === "peer") existing.peer = patch.peer
      if (patch.alias && !existing.alias) existing.alias = patch.alias
      if (patch.task && !existing.task) existing.task = patch.task
      if (patch.status) existing.status = patch.status
      if (patch.isLive || liveActive) existing.isLive = true
      if (liveGeneration !== undefined) existing.liveGeneration = liveGeneration
      return
    }
    byKey.set(key, {
      sessionId,
      peer: patch.peer ?? live?.peer ?? "peer",
      alias: patch.alias ?? null,
      task: patch.task ?? null,
      status: patch.status ?? null,
      isLive: Boolean(patch.isLive || liveActive),
      ...(liveGeneration !== undefined ? { liveGeneration } : {}),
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
    upsert(live.sessionId, {
      peer: live.peer,
      isLive: !live.closed,
      liveGeneration: live.generation,
    })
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
  /** Earliest server stream timestamp (epoch ms) seen for this live session. */
  startedAtMs: number | undefined
  /** Live snapshots carried forward from earlier uncheckpointed generations. */
  previousMessages: readonly UIMessage[]
  /** Stable array snapshot `[...previousMessages, ...(message ? [message] : [])]`. */
  messagesSnapshot: readonly UIMessage[]
  peer?: string
  seenKeys: Set<string>
  /** Null until the first chunk arrives, and again once the reader stops. */
  controller: ReadableStreamDefaultController<UIMessageChunk> | null
  reader: Promise<void> | null
  closed: boolean
  message: UIMessage | undefined
}

export type UnobservedPeerSnapshot = {
  baseline: HistoryBaseline
  startedAtMs: number | undefined
  messages: readonly UIMessage[]
}

function normalizeSessionId(sessionId: string): string {
  return sessionId.toLowerCase()
}

const EMPTY_PEER_SESSIONS: readonly PeerSessionSnapshot[] = []
const EMPTY_LIVE_MESSAGES: readonly UIMessage[] = []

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
  // Minimum baselines and snapshots from unobserved closed sessions or known
  // prior-turn peers whose pre-turn baseline capture failed/timed out:
  // `hasBaseline()` stays false so the next turn re-fetches exact history,
  // while reopening a collapsed card overlays the unsaved snapshot and keeps
  // polling until persisted history reflects every live part (text or tools).
  private readonly unobservedFloors = new Map<string, HistoryBaseline>()
  private readonly unobservedSnapshots = new Map<
    string,
    UnobservedPeerSnapshot
  >()
  // Archived live snapshots from closed generations that were superseded before
  // persistence caught up, so older cards never drop to empty while recovering.
  private readonly archivedGenerations = new Map<
    string,
    Map<number, readonly UIMessage[]>
  >()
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
      // Archive the prior generation's snapshot for any still-recovering card
      // and carry its uncheckpointed messages forward onto the new generation
      // so neither card loses unsaved output and a delayed Turn 1 checkpoint
      // cannot satisfy Turn 2.
      const priorMessages = session.messagesSnapshot
      if (priorMessages.length > 0) {
        let archived = this.archivedGenerations.get(key)
        if (!archived) {
          archived = new Map()
          this.archivedGenerations.set(key, archived)
        }
        archived.set(session.generation, priorMessages)
      }
      session = this.createSession(
        data.session_id,
        session.seenKeys,
        session.peer,
        session.baseline,
        priorMessages,
        session.startedAtMs
      )
      this.sessions.set(key, session)
      generationAdvanced = true
    }
    if (data.stream_time_ms !== undefined) {
      session.startedAtMs =
        session.startedAtMs === undefined
          ? data.stream_time_ms
          : Math.min(session.startedAtMs, data.stream_time_ms)
    }
    if (data.peer && session.peer !== data.peer) {
      session.peer = data.peer
      this.refreshPeerSnapshot()
    } else if (generationAdvanced && session.peer) {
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

  /** All uncheckpointed live messages for the active session (including rolled-over prior generations). */
  getMessages(sessionId: string): readonly UIMessage[] {
    return (
      this.sessions.get(normalizeSessionId(sessionId))?.messagesSnapshot ??
      EMPTY_LIVE_MESSAGES
    )
  }

  /** Live messages pinned to one specific generation (active or archived). */
  getGenerationMessages(
    sessionId: string,
    generation: number
  ): readonly UIMessage[] {
    const key = normalizeSessionId(sessionId)
    const active = this.sessions.get(key)
    if (active && active.generation === generation) {
      return active.messagesSnapshot
    }
    return (
      this.archivedGenerations.get(key)?.get(generation) ?? EMPTY_LIVE_MESSAGES
    )
  }

  /** Monotonic generation of the active live session, if any. */
  getGeneration(sessionId: string): number | undefined {
    return this.sessions.get(normalizeSessionId(sessionId))?.generation
  }

  /** Whether this store has already recorded a settled baseline for a session. */
  hasBaseline(sessionId: string): boolean {
    return this.adoptedBaselines.has(normalizeSessionId(sessionId))
  }

  /** Earliest server stream timestamp (epoch ms) for the active live session, if any. */
  getStartedAtMs(sessionId: string): number | undefined {
    const key = normalizeSessionId(sessionId)
    return (
      this.sessions.get(key)?.startedAtMs ??
      this.unobservedSnapshots.get(key)?.startedAtMs
    )
  }

  /** Minimum baseline floor recorded from unobserved completed turns. */
  getUnobservedFloor(sessionId: string): HistoryBaseline | undefined {
    return this.unobservedFloors.get(normalizeSessionId(sessionId))
  }

  /** Unsaved live snapshot retained from an unobserved completed turn, if any. */
  getUnobservedSnapshot(sessionId: string): UnobservedPeerSnapshot | undefined {
    return this.unobservedSnapshots.get(normalizeSessionId(sessionId))
  }

  /** Clear a recovered unobserved snapshot once persisted history reflects all its parts. */
  clearUnobservedSnapshot(sessionId: string): void {
    const key = normalizeSessionId(sessionId)
    const removedSnapshot = this.unobservedSnapshots.delete(key)
    const removedFloor = this.unobservedFloors.delete(key)
    if (removedSnapshot || removedFloor) {
      this.notify(key)
    }
  }

  /** Pre-turn history baseline recorded before the active live session began. */
  getBaseline(sessionId: string): HistoryBaseline {
    const key = normalizeSessionId(sessionId)
    return (
      this.sessions.get(key)?.baseline ??
      this.adoptedBaselines.get(key) ??
      this.unobservedFloors.get(key) ??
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
    if (this.unobservedSnapshots.has(key)) return
    const floor = this.unobservedFloors.get(key)
    if (floor && !meetsHistoryBaseline(baseline, floor)) {
      return
    }
    if (floor) {
      this.unobservedFloors.delete(key)
    }
    const existing = this.adoptedBaselines.get(key)
    const next = existing ? maxHistoryBaseline(existing, baseline) : baseline
    this.adoptedBaselines.set(key, next)
    if (floor) {
      this.notify(key)
    }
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
        const closing = this.sessions.get(key)
        if (closing?.closed) {
          this.dropUnobservedSession(key, closing)
        }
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
          this.dropUnobservedSession(key, session)
        }
      })
    )
    this.refreshPeerSnapshot()
  }

  /**
   * Discard a closed session with no active subscribers and invalidate any
   * stale `adoptedBaselines` entry so the next follow-up turn re-snapshots
   * persisted history while preserving a monotonic floor from live output.
   */
  private dropUnobservedSession(key: string, session: SubagentSession): void {
    const liveCounts = countLiveMessagesBaseline(session.messagesSnapshot)
    const floor = addHistoryBaselines(session.baseline, liveCounts)
    const existingFloor = this.unobservedFloors.get(key)
    this.unobservedFloors.set(
      key,
      existingFloor ? maxHistoryBaseline(existingFloor, floor) : floor
    )
    if (session.messagesSnapshot.length > 0) {
      this.unobservedSnapshots.set(key, {
        baseline: session.baseline,
        startedAtMs: session.startedAtMs,
        messages: session.messagesSnapshot,
      })
    }
    this.adoptedBaselines.delete(key)
    this.archivedGenerations.delete(key)
    session.seenKeys.clear()
    this.sessions.delete(key)
    this.closeReader(session)
    if (session.peer) {
      this.refreshPeerSnapshot()
    }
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
    if (
      options?.expectedGeneration !== undefined &&
      (!session || session.generation !== options.expectedGeneration)
    ) {
      const archived = this.archivedGenerations.get(key)
      if (archived?.delete(options.expectedGeneration)) {
        if (archived.size === 0) {
          this.archivedGenerations.delete(key)
        }
        this.notify(key)
      }
      return
    }
    if (!session) return
    if (options?.adoptedBaseline) {
      const existing = this.adoptedBaselines.get(key)
      const floor = this.unobservedFloors.get(key)
      let next = existing
        ? maxHistoryBaseline(existing, options.adoptedBaseline)
        : options.adoptedBaseline
      if (floor) {
        next = maxHistoryBaseline(next, floor)
      }
      this.adoptedBaselines.set(key, next)
      this.unobservedFloors.delete(key)
      this.unobservedSnapshots.delete(key)
    }
    const wasPeer = Boolean(session.peer)
    this.sessions.delete(key)
    this.archivedGenerations.delete(key)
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
    this.unobservedFloors.clear()
    this.unobservedSnapshots.clear()
    this.archivedGenerations.clear()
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
          generation: session.generation,
          closed: session.closed,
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
          item.generation === this.peerSnapshot[index]?.generation &&
          item.closed === this.peerSnapshot[index]?.closed &&
          item.message === this.peerSnapshot[index]?.message
      )
    if (same) return
    this.peerSnapshot = resolved
    for (const listener of this.peerListeners) listener()
  }

  private createSession(
    sessionId: string,
    seenKeys?: ReadonlySet<string>,
    peer?: string,
    baselineOverride?: HistoryBaseline,
    previousMessages: readonly UIMessage[] = EMPTY_LIVE_MESSAGES,
    startedAtMsOverride?: number
  ): SubagentSession {
    const key = normalizeSessionId(sessionId)
    const unobservedSnapshot =
      previousMessages.length === 0
        ? this.unobservedSnapshots.get(key)
        : undefined
    const carriedMessages = unobservedSnapshot
      ? unobservedSnapshot.messages
      : previousMessages
    const resolvedBaseline =
      baselineOverride ??
      unobservedSnapshot?.baseline ??
      this.adoptedBaselines.get(key) ??
      this.unobservedFloors.get(key) ??
      EMPTY_HISTORY_BASELINE
    const resolvedStartedAtMs =
      startedAtMsOverride ?? unobservedSnapshot?.startedAtMs
    if (unobservedSnapshot) {
      this.unobservedSnapshots.delete(key)
      this.unobservedFloors.delete(key)
    }
    return {
      sessionId,
      generation: this.nextGeneration++,
      baseline: resolvedBaseline,
      startedAtMs: resolvedStartedAtMs,
      previousMessages: carriedMessages,
      messagesSnapshot: carriedMessages,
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
      const keyedMessage: UIMessage =
        session.previousMessages.length > 0
          ? { ...message, id: `${message.id}:gen:${session.generation}` }
          : message
      session.message = keyedMessage
      session.messagesSnapshot =
        session.previousMessages.length > 0
          ? [...session.previousMessages, keyedMessage]
          : [keyedMessage]
      onMessage()
    }
  } catch (error) {
    console.error("Subagent stream ended unexpectedly", error)
  } finally {
    session.controller = null
  }
}
