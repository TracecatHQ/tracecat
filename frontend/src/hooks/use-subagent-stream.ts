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
  countHistoryBaseline,
  EMPTY_HISTORY_BASELINE,
  type HistoryBaseline,
  hasUncheckpointedLiveParts,
  maxHistoryBaseline,
  meetsHistoryBaseline,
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
const EMPTY_LIVE_MESSAGES: readonly UIMessage[] = []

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

function useSubagentLiveMessages(
  sessionId: string | null,
  pinnedGeneration: number | null
): readonly UIMessage[] {
  const store = useContext(SubagentStreamContext)?.store
  const subscribe = useCallback(
    (listener: () => void) =>
      store && sessionId ? store.subscribe(sessionId, listener) : noop,
    [store, sessionId]
  )
  const getSnapshot = useCallback(() => {
    if (!store || !sessionId) return EMPTY_LIVE_MESSAGES
    return pinnedGeneration !== null
      ? store.getGenerationMessages(sessionId, pinnedGeneration)
      : store.getMessages(sessionId)
  }, [pinnedGeneration, sessionId, store])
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
  const [dirtyGeneration, setDirtyGeneration] = useState<{
    sessionId: string
    generation: number
  } | null>(null)
  const [liveBaseline, setLiveBaseline] = useState<HistoryBaseline>(
    EMPTY_HISTORY_BASELINE
  )
  const [recoveryPaused, setRecoveryPaused] = useState(false)
  const [recoveryAttempt, setRecoveryAttempt] = useState(0)
  const peer = isPeer || keepLiveOverlay
  const parentStreaming =
    context?.status === "streaming" || context?.status === "submitted"
  // Only `ready` (or no live context) represents a settled parent turn;
  // `error` is a connection drop while the run may still be active.
  const parentSettled = !context || context.status === "ready"
  // Track the exact store generation this card owns so an older card (even if
  // still recovering from a delayed checkpoint) can never adopt or release a
  // newer turn's live snapshot.
  const ownedLiveRef = useRef<{
    sessionId: string
    generation: number
  } | null>(null)
  const unobservedFloor =
    peer && sessionId ? context?.store.getUnobservedFloor(sessionId) : undefined
  const unobservedSnapshot =
    peer && sessionId
      ? context?.store.getUnobservedSnapshot(sessionId)
      : undefined
  const isDirty = sessionId !== null && dirtyGeneration?.sessionId === sessionId
  const canUseLiveStore =
    !peer ||
    keepLiveOverlay ||
    isDirty ||
    unobservedFloor !== undefined ||
    (ownedLiveRef.current?.sessionId === sessionId && !parentSettled)
  const currentGeneration =
    canUseLiveStore && context?.store && sessionId
      ? context.store.getGeneration(sessionId)
      : undefined
  if (sessionId && currentGeneration !== undefined) {
    if (!peer || keepLiveOverlay) {
      ownedLiveRef.current = { sessionId, generation: currentGeneration }
    }
  } else if (ownedLiveRef.current?.sessionId !== sessionId) {
    ownedLiveRef.current = null
  }
  const ownedGeneration =
    ownedLiveRef.current?.sessionId === sessionId
      ? ownedLiveRef.current.generation
      : null
  const pinnedGeneration = !peer || keepLiveOverlay ? null : ownedGeneration
  const liveMessages = useSubagentLiveMessages(
    canUseLiveStore ? sessionId : null,
    pinnedGeneration
  )
  const hasLiveSnapshot = liveMessages.length > 0
  const ownsLiveGeneration =
    ownedGeneration !== null &&
    (currentGeneration === undefined ||
      currentGeneration === ownedGeneration ||
      hasLiveSnapshot)
  const isActiveDirty =
    isDirty &&
    ownedGeneration !== null &&
    dirtyGeneration?.generation === ownedGeneration &&
    ownsLiveGeneration
  // Clear stale dirty state if an archived generation was cleared without
  // this card needing to recover further.
  useEffect(() => {
    if (isDirty && !isActiveDirty) {
      ownedLiveRef.current = null
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
    }
  }, [isActiveDirty, isDirty])
  const effectiveLiveMessages =
    !peer || keepLiveOverlay || ownsLiveGeneration
      ? liveMessages
      : EMPTY_LIVE_MESSAGES
  const hasEffectiveLive = effectiveLiveMessages.length > 0
  const [unknownBaselineLocked, setUnknownBaselineLocked] = useState<{
    sessionId: string
    generation: number
  } | null>(null)
  const hasUnknownBaseline =
    peer && sessionId && context?.store
      ? context.store.hasUnknownBaseline(sessionId)
      : false
  const isUnknownBaselinePending =
    hasUnknownBaseline &&
    isActiveDirty &&
    ownedGeneration !== null &&
    (unknownBaselineLocked?.sessionId !== sessionId ||
      unknownBaselineLocked.generation !== ownedGeneration)
  const [belowUnobservedFloor, setBelowUnobservedFloor] = useState(false)
  const recovering =
    (adoptedSessionId !== sessionId && (finished || !parentStreaming)) ||
    (isActiveDirty && parentSettled) ||
    (belowUnobservedFloor && parentSettled)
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
  const persistedBaseline = useMemo(
    () => countHistoryBaseline(persistedMessages),
    [persistedMessages]
  )
  const isBelowUnobservedFloor =
    unobservedFloor !== undefined &&
    !meetsHistoryBaseline(persistedBaseline, unobservedFloor)
  useEffect(() => {
    setBelowUnobservedFloor(isBelowUnobservedFloor)
  }, [isBelowUnobservedFloor])
  const settledBaselineRef = useRef<{
    sessionId: string
    baseline: HistoryBaseline
  } | null>(null)
  const hasPersistedHistory =
    persistedSessionId !== undefined &&
    chat !== undefined &&
    !chatFetching &&
    !chatError &&
    hasSavedChildTranscript(chat)
  // Record settled persisted history while idle (`parentSettled` with no live
  // generation owned) so reopening Chat populates the store's pre-turn baseline
  // for both this card and any newly mounted follow-up turn card.
  useEffect(() => {
    if (
      peer &&
      parentSettled &&
      persistedSessionId &&
      !isActiveDirty &&
      ownedGeneration === null &&
      !isBelowUnobservedFloor &&
      chat !== undefined &&
      !chatError &&
      hasSavedChildTranscript(chat)
    ) {
      settledBaselineRef.current = {
        sessionId: persistedSessionId,
        baseline:
          settledBaselineRef.current?.sessionId === persistedSessionId
            ? maxHistoryBaseline(
                settledBaselineRef.current.baseline,
                persistedBaseline
              )
            : persistedBaseline,
      }
      context?.store.recordPersistedBaseline(
        persistedSessionId,
        persistedBaseline
      )
    }
  }, [
    chat,
    chatError,
    context?.store,
    isActiveDirty,
    isBelowUnobservedFloor,
    ownedGeneration,
    parentSettled,
    peer,
    persistedBaseline,
    persistedSessionId,
  ])
  // When a known prior-turn peer started this generation without a captured
  // pre-turn baseline (failed/timed-out prefetch or external turn start), lock
  // the baseline from the first persisted read so older saved replies cannot
  // substitute for uncheckpointed output.
  useEffect(() => {
    if (
      !isUnknownBaselinePending ||
      !sessionId ||
      ownedGeneration === null ||
      !hasPersistedHistory
    ) {
      return
    }
    setLiveBaseline((prev) => maxHistoryBaseline(prev, persistedBaseline))
    setUnknownBaselineLocked({ sessionId, generation: ownedGeneration })
  }, [
    hasPersistedHistory,
    isUnknownBaselinePending,
    ownedGeneration,
    persistedBaseline,
    sessionId,
  ])
  // Mark any active peer card dirty as soon as live chunks arrive for a new
  // generation. Take the pre-turn baseline strictly from settled history
  // recorded by this card or `SubagentStreamStore` — never from mid-turn
  // reconnect fetches.
  useEffect(() => {
    if (
      keepLiveOverlay &&
      hasEffectiveLive &&
      sessionId &&
      currentGeneration !== undefined &&
      (dirtyGeneration?.sessionId !== sessionId ||
        dirtyGeneration.generation !== currentGeneration)
    ) {
      const storeBaseline =
        context?.store.getBaseline(sessionId) ?? EMPTY_HISTORY_BASELINE
      const settledBaseline =
        settledBaselineRef.current?.sessionId === sessionId
          ? settledBaselineRef.current.baseline
          : EMPTY_HISTORY_BASELINE
      setLiveBaseline(maxHistoryBaseline(storeBaseline, settledBaseline))
      setDirtyGeneration({ sessionId, generation: currentGeneration })
    }
  }, [
    context?.store,
    currentGeneration,
    dirtyGeneration,
    hasEffectiveLive,
    keepLiveOverlay,
    sessionId,
  ])
  const liveMessagesRef = useRef(effectiveLiveMessages)
  liveMessagesRef.current = effectiveLiveMessages
  const liveBaselineRef = useRef(liveBaseline)
  liveBaselineRef.current = liveBaseline
  const unknownBaselinePendingRef = useRef(isUnknownBaselinePending)
  unknownBaselinePendingRef.current = isUnknownBaselinePending
  const hadPersistedBeforeSettleRef = useRef(false)
  hadPersistedBeforeSettleRef.current =
    adoptedSessionId === sessionId || chat !== undefined
  const [settledRefreshAttempted, setSettledRefreshAttempted] = useState(false)
  useEffect(() => {
    if (!isActiveDirty || !parentSettled) {
      setSettledRefreshAttempted(false)
    }
  }, [isActiveDirty, parentSettled])
  // Immediately refetch once the parent settles (`ready`), never on a transient
  // disconnect (`error`). Clear dirty only once the refreshed server history
  // actually reflects the live parts (otherwise keep polling via `recovering`).
  useEffect(() => {
    if (!parentSettled || !sessionId || !isActiveDirty) return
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
      const currentLive = liveMessagesRef.current
      if (currentLive.length === 0) {
        setDirtyGeneration(null)
        setLiveBaseline(EMPTY_HISTORY_BASELINE)
        return
      }
      if (!freshChat) return
      const freshPersisted = transformMessages(
        (freshChat.messages ?? []).map(toUIMessage)
      ).filter((message) => message.role !== "user")
      let effectiveBaseline = liveBaselineRef.current
      if (unknownBaselinePendingRef.current && ownedGeneration !== null) {
        effectiveBaseline = maxHistoryBaseline(
          effectiveBaseline,
          countHistoryBaseline(freshPersisted)
        )
        liveBaselineRef.current = effectiveBaseline
        unknownBaselinePendingRef.current = false
        setLiveBaseline(effectiveBaseline)
        setUnknownBaselineLocked({ sessionId, generation: ownedGeneration })
      }
      if (
        !hasUncheckpointedLiveParts(
          freshPersisted,
          transformMessages([...currentLive]),
          effectiveBaseline
        )
      ) {
        setDirtyGeneration(null)
        setLiveBaseline(EMPTY_HISTORY_BASELINE)
      }
    })
    return () => {
      cancelled = true
    }
  }, [isActiveDirty, ownedGeneration, parentSettled, refetchChat, sessionId])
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
  // poll catches up to the live messages after settlement, clear dirty.
  useEffect(() => {
    if (
      !parentSettled ||
      !isActiveDirty ||
      !settledRefreshAttempted ||
      !hasPersistedHistory ||
      !chat ||
      isUnknownBaselinePending
    ) {
      return
    }
    if (!hasEffectiveLive) {
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
      return
    }
    if (
      !hasUncheckpointedLiveParts(
        persistedMessages,
        transformMessages([...effectiveLiveMessages]),
        liveBaseline
      )
    ) {
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
    }
  }, [
    chat,
    effectiveLiveMessages,
    hasEffectiveLive,
    hasPersistedHistory,
    isActiveDirty,
    isUnknownBaselinePending,
    liveBaseline,
    parentSettled,
    persistedMessages,
    settledRefreshAttempted,
  ])
  useEffect(() => {
    if (
      hasPersistedHistory &&
      persistedSessionId &&
      !isActiveDirty &&
      !isBelowUnobservedFloor
    ) {
      setAdoptedSessionId(persistedSessionId)
      if (!peer) {
        context?.store.release(persistedSessionId)
      } else if (parentSettled && ownedGeneration !== null) {
        ownedLiveRef.current = null
        settledBaselineRef.current = {
          sessionId: persistedSessionId,
          baseline:
            settledBaselineRef.current?.sessionId === persistedSessionId
              ? maxHistoryBaseline(
                  settledBaselineRef.current.baseline,
                  persistedBaseline
                )
              : persistedBaseline,
        }
        context?.store.release(persistedSessionId, {
          expectedGeneration: ownedGeneration,
          adoptedBaseline: persistedBaseline,
        })
      }
    }
  }, [
    context?.store,
    hasPersistedHistory,
    isActiveDirty,
    isBelowUnobservedFloor,
    ownedGeneration,
    parentSettled,
    peer,
    persistedBaseline,
    persistedSessionId,
  ])

  const shouldOverlayLive =
    hasEffectiveLive &&
    ((keepLiveOverlay && parentStreaming) ||
      isActiveDirty ||
      (peer && ownsLiveGeneration && !parentSettled))
  const messages = useMemo(() => {
    if (!hasPersistedHistory && hasEffectiveLive) {
      return transformMessages([...effectiveLiveMessages])
    }
    if (!hasPersistedHistory && isBelowUnobservedFloor && unobservedSnapshot) {
      return transformMessages([...unobservedSnapshot.messages])
    }
    if (!persistedSessionId || !chat) {
      return []
    }
    // The task prompt is shown on the card itself; peer messages have `role: "system"`
    // and stay in view for persistent peer threads.
    if (shouldOverlayLive && hasEffectiveLive) {
      const transformedLive = transformMessages([...effectiveLiveMessages])
      return mergePersistedAndLiveMessages(
        persistedMessages,
        transformedLive,
        liveBaseline
      )
    }
    if (isBelowUnobservedFloor && unobservedSnapshot) {
      return mergePersistedAndLiveMessages(
        persistedMessages,
        transformMessages([...unobservedSnapshot.messages]),
        unobservedSnapshot.baseline
      )
    }
    return persistedMessages
  }, [
    chat,
    effectiveLiveMessages,
    hasEffectiveLive,
    isBelowUnobservedFloor,
    liveBaseline,
    hasPersistedHistory,
    persistedMessages,
    persistedSessionId,
    shouldOverlayLive,
    unobservedSnapshot,
  ])

  return {
    messages,
    isLive:
      parentStreaming &&
      hasEffectiveLive &&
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
