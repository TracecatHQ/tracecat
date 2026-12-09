import type { ChatStatus, UIMessage } from "ai"
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react"
import type { AgentSessionsGetSessionVercelResponse } from "@/client"
import { useGetChatVercel } from "@/hooks/use-chat"
import {
  CANCELLED_DATA_PART_TYPE,
  toUIMessage,
  transformMessages,
} from "@/lib/chat"
import {
  countAssistantTextEntries,
  hasUncheckpointedLiveParts,
  mergePersistedAndLiveMessages,
  type PeerSessionSnapshot,
  type SubagentStreamStore,
} from "@/lib/subagent-stream"
import { useOptionalWorkspaceId } from "@/providers/workspace-id"

const RECOVERY_TIMEOUT_MS = 60_000

/** Live child-session transcripts for the chat that renders subagent cards. */
export type SubagentStreamContextValue = {
  store: SubagentStreamStore
  workspaceId: string
  status: ChatStatus
}

/**
 * Provided by chat panes with a live stream. Without it, subagent cards fall
 * back to the child's persisted transcript.
 */
export const SubagentStreamContext =
  createContext<SubagentStreamContextValue | null>(null)

function noop() {}

const EMPTY_PEER_SESSIONS: readonly PeerSessionSnapshot[] = []

/** Subscribe to all peer-tagged live sessions streaming under the active chat. */
export function useLivePeerSessions(): readonly PeerSessionSnapshot[] {
  const store = useContext(SubagentStreamContext)?.store
  const subscribe = useCallback(
    (listener: () => void) => (store ? store.subscribePeers(listener) : noop),
    [store]
  )
  const getSnapshot = useCallback(
    () => (store ? store.getPeerSessions() : EMPTY_PEER_SESSIONS),
    [store]
  )
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
}

function hasSavedChildTranscript(
  chat: AgentSessionsGetSessionVercelResponse | undefined
): boolean {
  // Child sessions checkpoint their history when they settle, after the
  // parent's `subagent` result may already have arrived. A prompt alone (or an
  // empty response) belongs to a child whose history is not saved yet. A child
  // stopped before replying saves only its cancelled marker.
  return Boolean(
    chat?.messages?.some(
      (message) =>
        message.role === "assistant" ||
        message.parts.some((part) => part.type === CANCELLED_DATA_PART_TYPE)
    ) ||
      (chat && "last_error" in chat && chat.last_error)
  )
}

/** Subscribe to the live transcript of a child session, if one is streaming. */
export function useSubagentLiveMessage(
  sessionId: string | null
): UIMessage | undefined {
  const store = useContext(SubagentStreamContext)?.store
  const subscribe = useCallback(
    (listener: () => void) =>
      store && sessionId ? store.subscribe(sessionId, listener) : noop,
    [store, sessionId]
  )
  const getSnapshot = useCallback(
    () => (store && sessionId ? store.getMessage(sessionId) : undefined),
    [store, sessionId]
  )
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
}

/**
 * Transcript for a subagent card.
 *
 * Keeps live text visible until the child's saved history loads. A finished
 * child's history can be saved after the parent's result arrives, and the
 * parent connection can stop early, so both poll for the settled child's
 * history without treating the last live snapshot as a live stream.
 */
export function useSubagentTranscript({
  sessionId,
  finished,
  isPeer = false,
  keepLiveOverlay = false,
}: {
  sessionId: string | null
  finished: boolean
  /** Persistent peer thread cards share a session across multiple root turns. */
  isPeer?: boolean
  /** Active turn's peer card overlays follow-up live chunks on saved history. */
  keepLiveOverlay?: boolean
}): {
  messages: UIMessage[]
  isLive: boolean
  isLoading: boolean
  isError: boolean
  isRecoveryPaused: boolean
  retryRecovery: () => void
} {
  const context = useContext(SubagentStreamContext)
  const fallbackWorkspaceId = useOptionalWorkspaceId()
  const workspaceId = context?.workspaceId ?? fallbackWorkspaceId
  const [adoptedSessionId, setAdoptedSessionId] = useState<string | null>(null)
  const [dirtySessionId, setDirtySessionId] = useState<string | null>(null)
  const [liveBaselineCount, setLiveBaselineCount] = useState(0)
  const [recoveryPaused, setRecoveryPaused] = useState(false)
  const [recoveryAttempt, setRecoveryAttempt] = useState(0)
  const peer = isPeer || keepLiveOverlay
  const parentStreaming =
    context?.status === "streaming" || context?.status === "submitted"
  // Only `ready` (or no live context) represents a settled parent turn;
  // `error` is a connection drop while the run may still be active.
  const parentSettled = !context || context.status === "ready"
  // Remember whether this mounted card actually owned a live peer turn, so an
  // older historical peer card never releases another turn's active stream.
  const ownedLiveSessionRef = useRef<string | null>(null)
  if (!peer || keepLiveOverlay) {
    ownedLiveSessionRef.current = sessionId
  } else if (ownedLiveSessionRef.current !== sessionId) {
    ownedLiveSessionRef.current = null
  }
  const ownsLiveSession =
    sessionId !== null && ownedLiveSessionRef.current === sessionId
  const isDirty = sessionId !== null && dirtySessionId === sessionId
  const canUseLiveStore =
    !peer || keepLiveOverlay || isDirty || (ownsLiveSession && !parentSettled)
  const liveMessage = useSubagentLiveMessage(canUseLiveStore ? sessionId : null)
  const recovering =
    (adoptedSessionId !== sessionId && (finished || !parentStreaming)) ||
    (isDirty && parentSettled)
  useEffect(() => {
    setRecoveryPaused(false)
    if (!recovering || !sessionId) return
    const timeout = setTimeout(
      () => setRecoveryPaused(true),
      RECOVERY_TIMEOUT_MS
    )
    return () => clearTimeout(timeout)
  }, [recovering, sessionId, recoveryAttempt])
  const retryRecovery = useCallback(() => {
    setRecoveryAttempt((attempt) => attempt + 1)
  }, [])
  const persistedSessionId =
    (peer || recovering || adoptedSessionId === sessionId) &&
    sessionId &&
    workspaceId
      ? sessionId
      : undefined
  const { chat, chatLoading, chatFetching, chatError, refetchChat } =
    useGetChatVercel({
      chatId: persistedSessionId,
      workspaceId: workspaceId ?? "",
      ...(recovering
        ? { refetchInterval: 3_000, enabled: !recoveryPaused, retry: false }
        : peer
          ? { retry: false }
          : {}),
    })
  const persistedMessages = useMemo(
    () =>
      persistedSessionId && chat
        ? transformMessages((chat.messages ?? []).map(toUIMessage)).filter(
            (message) => message.role !== "user"
          )
        : [],
    [chat, persistedSessionId]
  )
  const persistedTextCount = useMemo(
    () => countAssistantTextEntries(persistedMessages),
    [persistedMessages]
  )
  const baselineLockedRef = useRef(false)
  const hasPersistedHistory =
    persistedSessionId !== undefined &&
    chat !== undefined &&
    !chatFetching &&
    !chatError &&
    hasSavedChildTranscript(chat)
  // Mark any active peer card dirty as soon as live chunks arrive (whether it
  // previously adopted history or just mounted in a follow-up turn). Lock the
  // pre-turn assistant text count once prior history is loaded while the peer
  // is still running (`!finished`), so identical repeated replies like "Done"
  // are never mistaken for an earlier turn's checkpoint.
  useEffect(() => {
    if (
      keepLiveOverlay &&
      parentStreaming &&
      liveMessage !== undefined &&
      sessionId &&
      dirtySessionId !== sessionId
    ) {
      if (
        adoptedSessionId === sessionId ||
        (!finished && hasPersistedHistory)
      ) {
        setLiveBaselineCount(persistedTextCount)
        baselineLockedRef.current = true
      } else {
        setLiveBaselineCount(0)
        baselineLockedRef.current = false
      }
      setDirtySessionId(sessionId)
    }
  }, [
    adoptedSessionId,
    dirtySessionId,
    finished,
    hasPersistedHistory,
    keepLiveOverlay,
    liveMessage,
    parentStreaming,
    persistedTextCount,
    sessionId,
  ])
  // If a newly mounted peer card's mount fetch resolves with prior-turn history
  // while the current peer turn is still running (`!finished`), capture that
  // monotonic text count as the pre-turn baseline before settlement.
  useEffect(() => {
    if (
      keepLiveOverlay &&
      parentStreaming &&
      !finished &&
      isDirty &&
      hasPersistedHistory &&
      !baselineLockedRef.current
    ) {
      setLiveBaselineCount(persistedTextCount)
      baselineLockedRef.current = true
    }
  }, [
    finished,
    hasPersistedHistory,
    isDirty,
    keepLiveOverlay,
    parentStreaming,
    persistedTextCount,
  ])
  const liveMessageRef = useRef(liveMessage)
  liveMessageRef.current = liveMessage
  const liveBaselineRef = useRef(liveBaselineCount)
  liveBaselineRef.current = liveBaselineCount
  const hadPersistedBeforeSettleRef = useRef(false)
  hadPersistedBeforeSettleRef.current =
    adoptedSessionId === sessionId || chat !== undefined
  const [settledRefreshAttempted, setSettledRefreshAttempted] = useState(false)
  useEffect(() => {
    if (!isDirty || !parentSettled) {
      setSettledRefreshAttempted(false)
    }
  }, [isDirty, parentSettled])
  // Immediately refetch once the parent settles (`ready`), never on a transient
  // disconnect (`error`). Clear dirty only once the refreshed server history
  // actually reflects the live parts (otherwise keep polling via `recovering`).
  useEffect(() => {
    if (!parentSettled || !sessionId || dirtySessionId !== sessionId) return
    if (!hadPersistedBeforeSettleRef.current) {
      // Newly mounted query just enabled via `recovering`; let its initial
      // fetch complete and be checked by the watcher effect below.
      setSettledRefreshAttempted(true)
      return
    }
    let cancelled = false
    const refresh = refetchChat ? refetchChat() : Promise.resolve(undefined)
    void refresh.then((result) => {
      if (cancelled) return
      setSettledRefreshAttempted(true)
      const freshChat =
        result && typeof result === "object" && "data" in result
          ? (result.data as AgentSessionsGetSessionVercelResponse | undefined)
          : undefined
      const currentLive = liveMessageRef.current
      if (!currentLive) {
        setDirtySessionId(null)
        setLiveBaselineCount(0)
        baselineLockedRef.current = false
        return
      }
      if (!freshChat) return
      const freshPersisted = transformMessages(
        (freshChat.messages ?? []).map(toUIMessage)
      ).filter((message) => message.role !== "user")
      if (
        !hasUncheckpointedLiveParts(
          freshPersisted,
          transformMessages([currentLive]),
          liveBaselineRef.current
        )
      ) {
        setDirtySessionId(null)
        setLiveBaselineCount(0)
        baselineLockedRef.current = false
      }
    })
    return () => {
      cancelled = true
    }
  }, [dirtySessionId, parentSettled, refetchChat, sessionId])
  useEffect(() => {
    if (
      recovering &&
      !chatFetching &&
      (chatError?.status === 403 || chatError?.status === 404)
    ) {
      setRecoveryPaused(true)
    }
  }, [recovering, chatFetching, chatError])
  // If a newly mounted card's initial fetch or a delayed server checkpoint
  // poll catches up to the live message after settlement, clear dirty.
  useEffect(() => {
    if (
      !parentSettled ||
      !isDirty ||
      !settledRefreshAttempted ||
      !hasPersistedHistory ||
      !chat
    ) {
      return
    }
    if (!liveMessage) {
      setDirtySessionId(null)
      setLiveBaselineCount(0)
      baselineLockedRef.current = false
      return
    }
    if (
      !hasUncheckpointedLiveParts(
        persistedMessages,
        transformMessages([liveMessage]),
        liveBaselineCount
      )
    ) {
      setDirtySessionId(null)
      setLiveBaselineCount(0)
      baselineLockedRef.current = false
    }
  }, [
    chat,
    hasPersistedHistory,
    isDirty,
    liveBaselineCount,
    liveMessage,
    parentSettled,
    persistedMessages,
    settledRefreshAttempted,
  ])
  useEffect(() => {
    if (hasPersistedHistory && persistedSessionId && !isDirty) {
      setAdoptedSessionId(persistedSessionId)
      if (!peer || (parentSettled && ownsLiveSession)) {
        context?.store.release(persistedSessionId)
      }
    }
  }, [
    context?.store,
    hasPersistedHistory,
    isDirty,
    ownsLiveSession,
    parentSettled,
    peer,
    persistedSessionId,
  ])

  const shouldOverlayLive =
    liveMessage !== undefined &&
    ((keepLiveOverlay && parentStreaming) ||
      isDirty ||
      (peer && ownsLiveSession && !parentSettled))
  const messages = useMemo(() => {
    if (!hasPersistedHistory && liveMessage) {
      return transformMessages([liveMessage])
    }
    if (!persistedSessionId || !chat) {
      return []
    }
    // The task prompt is shown on the card itself; peer messages have `role: "system"`
    // and stay in view for persistent peer threads.
    if (shouldOverlayLive && liveMessage) {
      const liveMessages = transformMessages([liveMessage])
      return mergePersistedAndLiveMessages(
        persistedMessages,
        liveMessages,
        liveBaselineCount
      )
    }
    return persistedMessages
  }, [
    chat,
    liveBaselineCount,
    liveMessage,
    hasPersistedHistory,
    persistedMessages,
    persistedSessionId,
    shouldOverlayLive,
  ])

  return {
    messages,
    isLive:
      parentStreaming &&
      liveMessage !== undefined &&
      (!hasPersistedHistory || keepLiveOverlay),
    // A finished child's card keeps loading until its history is saved.
    isLoading:
      persistedSessionId !== undefined &&
      (chatLoading || (finished && recovering && !recoveryPaused)),
    isError: persistedSessionId !== undefined && chatError != null,
    isRecoveryPaused: recovering && recoveryPaused,
    retryRecovery,
  }
}
