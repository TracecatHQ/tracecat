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
  liveGeneration,
}: {
  sessionId: string | null
  finished: boolean
  /** Persistent peer thread cards share a session across multiple root turns. */
  isPeer?: boolean
  /** Active turn's peer card overlays follow-up live chunks on saved history. */
  keepLiveOverlay?: boolean
  /**
   * Store generation explicitly attached to this turn's peer card.
   * Lets only the current turn's card adopt its buffered generation when
   * reopened during a disconnect (`status === "error"`) or after settlement
   * (`status === "ready"`), without letting historical cards claim it.
   */
  liveGeneration?: number
}): {
  messages: UIMessage[]
  isLive: boolean
  isLoading: boolean
  isError: boolean
  isRecoveryPaused: boolean
  retryRecovery: () => void
} {
  const context = useContext(SubagentStreamContext)
  const store = context?.store
  const fallbackWorkspaceId = useOptionalWorkspaceId()
  const workspaceId = context?.workspaceId ?? fallbackWorkspaceId
  const [adoptedSessionId, setAdoptedSessionId] = useState<string | null>(null)
  const [dirtyGeneration, setDirtyGeneration] = useState<{
    store: SubagentStreamStore
    sessionId: string
    generation: number
  } | null>(null)
  const [detachedRecovery, setDetachedRecovery] = useState<{
    sessionId: string
    messages: readonly UIMessage[]
    baseline: HistoryBaseline
    startedAtMs: number | undefined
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
  // Track the exact `(store, sessionId, generation)` this card owns so an older
  // card (even if still recovering from a delayed checkpoint or across a
  // reconnect that replaces `SubagentStreamStore` and restarts generation
  // numbering at 1) can never adopt or release a newer turn's live snapshot.
  const ownedLiveRef = useRef<{
    store: SubagentStreamStore
    sessionId: string
    generation: number
  } | null>(null)
  // Remember the `(store, sessionId, generation)` this card already transitioned
  // through dirty-marking so reopening a settled card marks its attached
  // generation dirty once without re-dirtying or re-adopting after recovery.
  const markedDirtyRef = useRef<{
    store: SubagentStreamStore
    sessionId: string
    generation: number
  } | null>(null)
  if (
    ownedLiveRef.current &&
    (ownedLiveRef.current.store !== store ||
      ownedLiveRef.current.sessionId !== sessionId)
  ) {
    ownedLiveRef.current = null
  }
  if (
    markedDirtyRef.current &&
    (markedDirtyRef.current.store !== store ||
      markedDirtyRef.current.sessionId !== sessionId)
  ) {
    markedDirtyRef.current = null
  }
  const unobservedFloor =
    peer && sessionId ? store?.getUnobservedFloor(sessionId) : undefined
  const unobservedSnapshot =
    peer && sessionId ? store?.getUnobservedSnapshot(sessionId) : undefined
  const isDirty =
    sessionId !== null &&
    store !== undefined &&
    dirtyGeneration?.store === store &&
    dirtyGeneration.sessionId === sessionId
  const canAdoptAttachedGeneration =
    peer &&
    store !== undefined &&
    liveGeneration !== undefined &&
    ownedLiveRef.current === null &&
    markedDirtyRef.current?.generation !== liveGeneration
  const canUseLiveStore =
    !peer ||
    keepLiveOverlay ||
    canAdoptAttachedGeneration ||
    isDirty ||
    unobservedFloor !== undefined ||
    unobservedSnapshot !== undefined ||
    (ownedLiveRef.current !== null && !parentSettled)
  const currentGeneration =
    canUseLiveStore && store && sessionId
      ? store.getGeneration(sessionId)
      : undefined
  if (store && sessionId && currentGeneration !== undefined) {
    if (
      !peer ||
      keepLiveOverlay ||
      (canAdoptAttachedGeneration && currentGeneration === liveGeneration)
    ) {
      ownedLiveRef.current = {
        store,
        sessionId,
        generation: currentGeneration,
      }
    }
  }
  const ownedGeneration = ownedLiveRef.current?.generation ?? null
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
  const effectiveLiveMessages =
    !peer || keepLiveOverlay || ownsLiveGeneration
      ? liveMessages
      : EMPTY_LIVE_MESSAGES
  const hasEffectiveLive = effectiveLiveMessages.length > 0
  const needsDirtyMark =
    store !== undefined &&
    sessionId !== null &&
    currentGeneration !== undefined &&
    hasEffectiveLive &&
    (keepLiveOverlay ||
      (peer &&
        liveGeneration !== undefined &&
        ownedGeneration === liveGeneration &&
        ownedGeneration === currentGeneration)) &&
    (dirtyGeneration?.store !== store ||
      dirtyGeneration.sessionId !== sessionId ||
      dirtyGeneration.generation !== currentGeneration) &&
    (markedDirtyRef.current?.store !== store ||
      markedDirtyRef.current.sessionId !== sessionId ||
      markedDirtyRef.current.generation !== currentGeneration)
  // Snapshot the latest active dirty live messages so if `SubagentStreamStore`
  // is replaced on Retry/reconnect before this peer checkpoints, the card can
  // detach from the new store without losing its buffered reply or cancelling
  // pending history recovery.
  const lastDirtySnapshotRef = useRef<{
    store: SubagentStreamStore
    sessionId: string
    generation: number
    messages: readonly UIMessage[]
    baseline: HistoryBaseline
    startedAtMs: number | undefined
  } | null>(null)
  const persistedMessagesRef = useRef<readonly UIMessage[]>([])
  const dirtyGenerationRef = useRef(dirtyGeneration)
  dirtyGenerationRef.current = dirtyGeneration
  const preserveDetachedIfUncheckpointed = useCallback(
    (
      target: {
        store: SubagentStreamStore
        sessionId: string
        generation: number
      } | null,
      persisted: readonly UIMessage[]
    ) => {
      if (!target) return
      const snap = lastDirtySnapshotRef.current
      if (
        !snap ||
        snap.store !== target.store ||
        snap.sessionId !== target.sessionId ||
        snap.generation !== target.generation ||
        snap.messages.length === 0
      ) {
        return
      }
      const transformed = transformMessages([...snap.messages])
      if (
        hasUncheckpointedLiveParts(
          persisted,
          transformed,
          snap.baseline,
          snap.startedAtMs
        )
      ) {
        setDetachedRecovery({
          sessionId: target.sessionId,
          messages: transformed,
          baseline: snap.baseline,
          startedAtMs: snap.startedAtMs,
        })
      }
    },
    []
  )
  // Clear stale dirty state if the store/session changed (e.g. reconnect) or
  // if the archived generation this card owned was cleared without further
  // recovery needed. Never wipe a pending transition to a newer owned
  // generation.
  useEffect(() => {
    if (!dirtyGeneration || needsDirtyMark) return
    const wrongScope =
      dirtyGeneration.store !== store || dirtyGeneration.sessionId !== sessionId
    const clearedOwnedArchive =
      isDirty &&
      dirtyGeneration.generation === ownedGeneration &&
      !ownsLiveGeneration
    if (wrongScope || clearedOwnedArchive) {
      if (dirtyGeneration.sessionId === sessionId) {
        preserveDetachedIfUncheckpointed(
          dirtyGeneration,
          persistedMessagesRef.current
        )
      }
      if (
        ownedLiveRef.current &&
        ownedLiveRef.current.store === dirtyGeneration.store &&
        ownedLiveRef.current.sessionId === dirtyGeneration.sessionId &&
        ownedLiveRef.current.generation === dirtyGeneration.generation
      ) {
        ownedLiveRef.current = null
      }
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
    }
  }, [
    dirtyGeneration,
    isDirty,
    needsDirtyMark,
    ownedGeneration,
    ownsLiveGeneration,
    preserveDetachedIfUncheckpointed,
    sessionId,
    store,
  ])
  const effectiveDirty = isActiveDirty || needsDirtyMark
  const activeDetachedRecovery =
    detachedRecovery && detachedRecovery.sessionId === sessionId
      ? detachedRecovery
      : null
  const hasDetachedRecovery = activeDetachedRecovery !== null
  const [pendingUnobservedRecovery, setPendingUnobservedRecovery] =
    useState(false)
  const recovering =
    (adoptedSessionId !== sessionId && (finished || !parentStreaming)) ||
    (effectiveDirty && parentSettled) ||
    (hasDetachedRecovery && parentSettled) ||
    (pendingUnobservedRecovery && parentSettled)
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
  persistedMessagesRef.current = persistedMessages
  const persistedBaseline = useMemo(
    () => countHistoryBaseline(persistedMessages),
    [persistedMessages]
  )
  const transformedUnobservedMessages = useMemo(
    () =>
      unobservedSnapshot
        ? transformMessages([...unobservedSnapshot.messages])
        : EMPTY_LIVE_MESSAGES,
    [unobservedSnapshot]
  )
  const liveStartedAtMs =
    peer && sessionId ? context?.store.getStartedAtMs(sessionId) : undefined
  const liveStartedAtMsRef = useRef(liveStartedAtMs)
  liveStartedAtMsRef.current = liveStartedAtMs
  if (
    isActiveDirty &&
    store &&
    sessionId &&
    ownedGeneration !== null &&
    effectiveLiveMessages.length > 0
  ) {
    lastDirtySnapshotRef.current = {
      store,
      sessionId,
      generation: ownedGeneration,
      messages: effectiveLiveMessages,
      baseline: liveBaseline,
      startedAtMs: liveStartedAtMs,
    }
  }
  const hasUnrecoveredDetached = useMemo(() => {
    if (
      !activeDetachedRecovery ||
      activeDetachedRecovery.messages.length === 0
    ) {
      return false
    }
    return hasUncheckpointedLiveParts(
      persistedMessages,
      activeDetachedRecovery.messages,
      activeDetachedRecovery.baseline,
      activeDetachedRecovery.startedAtMs
    )
  }, [activeDetachedRecovery, persistedMessages])
  const hasUnrecoveredUnobserved = useMemo(() => {
    if (unobservedSnapshot && transformedUnobservedMessages.length > 0) {
      return hasUncheckpointedLiveParts(
        persistedMessages,
        transformedUnobservedMessages,
        unobservedSnapshot.baseline,
        unobservedSnapshot.startedAtMs
      )
    }
    return (
      unobservedFloor !== undefined &&
      !meetsHistoryBaseline(persistedBaseline, unobservedFloor)
    )
  }, [
    persistedBaseline,
    persistedMessages,
    transformedUnobservedMessages,
    unobservedFloor,
    unobservedSnapshot,
  ])
  useEffect(() => {
    setPendingUnobservedRecovery(hasUnrecoveredUnobserved)
  }, [hasUnrecoveredUnobserved])
  const settledBaselineRef = useRef<{
    sessionId: string
    baseline: HistoryBaseline
  } | null>(null)
  const hasLoadedPersistedHistory =
    persistedSessionId !== undefined &&
    chat !== undefined &&
    !chatError &&
    hasSavedChildTranscript(chat)
  const hasPersistedHistory = hasLoadedPersistedHistory && !chatFetching
  // Once persisted history catches up to every part of an unobserved collapsed
  // turn (including tool-only results), clear the retained snapshot & floor and
  // record the exact settled baseline.
  useEffect(() => {
    if (
      peer &&
      parentSettled &&
      persistedSessionId &&
      !effectiveDirty &&
      !hasUnrecoveredDetached &&
      ownedGeneration === null &&
      !hasUnrecoveredUnobserved &&
      chat !== undefined &&
      !chatError &&
      hasSavedChildTranscript(chat)
    ) {
      if (unobservedSnapshot) {
        context?.store.clearUnobservedSnapshot(persistedSessionId)
      }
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
    effectiveDirty,
    hasUnrecoveredDetached,
    hasUnrecoveredUnobserved,
    ownedGeneration,
    parentSettled,
    peer,
    persistedBaseline,
    persistedSessionId,
    unobservedSnapshot,
  ])
  // Mark any active peer card dirty as soon as live chunks arrive for a new
  // generation. Take the pre-turn baseline strictly from settled history
  // recorded by this card or `SubagentStreamStore` — never from mid-turn
  // reconnect fetches.
  useEffect(() => {
    if (
      !needsDirtyMark ||
      !store ||
      !sessionId ||
      currentGeneration === undefined
    ) {
      return
    }
    markedDirtyRef.current = {
      store,
      sessionId,
      generation: currentGeneration,
    }
    const storeBaseline = store.getBaseline(sessionId)
    const settledBaseline =
      settledBaselineRef.current?.sessionId === sessionId
        ? settledBaselineRef.current.baseline
        : EMPTY_HISTORY_BASELINE
    setLiveBaseline(maxHistoryBaseline(storeBaseline, settledBaseline))
    setDirtyGeneration({ store, sessionId, generation: currentGeneration })
  }, [currentGeneration, needsDirtyMark, sessionId, store])
  const liveMessagesRef = useRef(effectiveLiveMessages)
  liveMessagesRef.current = effectiveLiveMessages
  const liveBaselineRef = useRef(liveBaseline)
  liveBaselineRef.current = liveBaseline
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
        const persisted = freshChat
          ? transformMessages(
              (freshChat.messages ?? []).map(toUIMessage)
            ).filter((message) => message.role !== "user")
          : persistedMessagesRef.current
        preserveDetachedIfUncheckpointed(dirtyGenerationRef.current, persisted)
        setDirtyGeneration(null)
        setLiveBaseline(EMPTY_HISTORY_BASELINE)
        return
      }
      if (!freshChat) return
      const freshPersisted = transformMessages(
        (freshChat.messages ?? []).map(toUIMessage)
      ).filter((message) => message.role !== "user")
      if (
        !hasUncheckpointedLiveParts(
          freshPersisted,
          transformMessages([...currentLive]),
          liveBaselineRef.current,
          liveStartedAtMsRef.current
        )
      ) {
        setDirtyGeneration(null)
        setLiveBaseline(EMPTY_HISTORY_BASELINE)
      }
    })
    return () => {
      cancelled = true
    }
  }, [
    isActiveDirty,
    parentSettled,
    preserveDetachedIfUncheckpointed,
    refetchChat,
    sessionId,
  ])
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
      !chat
    ) {
      return
    }
    if (!hasEffectiveLive) {
      preserveDetachedIfUncheckpointed(dirtyGeneration, persistedMessages)
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
      return
    }
    if (
      !hasUncheckpointedLiveParts(
        persistedMessages,
        transformMessages([...effectiveLiveMessages]),
        liveBaseline,
        liveStartedAtMs
      )
    ) {
      setDirtyGeneration(null)
      setLiveBaseline(EMPTY_HISTORY_BASELINE)
    }
  }, [
    chat,
    dirtyGeneration,
    effectiveLiveMessages,
    hasEffectiveLive,
    hasPersistedHistory,
    isActiveDirty,
    liveBaseline,
    liveStartedAtMs,
    parentSettled,
    persistedMessages,
    preserveDetachedIfUncheckpointed,
    settledRefreshAttempted,
  ])
  useEffect(() => {
    if (!parentSettled || !sessionId || !hasDetachedRecovery || isActiveDirty) {
      return
    }
    if (refetchChat) {
      void refetchChat()
    }
  }, [
    hasDetachedRecovery,
    isActiveDirty,
    parentSettled,
    refetchChat,
    sessionId,
  ])
  useEffect(() => {
    if (
      parentSettled &&
      activeDetachedRecovery &&
      hasPersistedHistory &&
      !hasUnrecoveredDetached
    ) {
      setDetachedRecovery(null)
    }
  }, [
    activeDetachedRecovery,
    hasPersistedHistory,
    hasUnrecoveredDetached,
    parentSettled,
  ])
  useEffect(() => {
    if (
      hasPersistedHistory &&
      persistedSessionId &&
      !effectiveDirty &&
      !hasUnrecoveredDetached &&
      !hasUnrecoveredUnobserved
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
    effectiveDirty,
    hasPersistedHistory,
    hasUnrecoveredDetached,
    hasUnrecoveredUnobserved,
    ownedGeneration,
    parentSettled,
    peer,
    persistedBaseline,
    persistedSessionId,
  ])

  const shouldOverlayLive =
    hasEffectiveLive &&
    ((keepLiveOverlay && parentStreaming) ||
      effectiveDirty ||
      (peer && ownsLiveGeneration && !parentSettled))
  let activeLiveBaseline = liveBaseline
  if (!isActiveDirty) {
    activeLiveBaseline = sessionId
      ? (context?.store.getBaseline(sessionId) ?? EMPTY_HISTORY_BASELINE)
      : EMPTY_HISTORY_BASELINE
  }
  const messages = useMemo(() => {
    if (!hasLoadedPersistedHistory && hasEffectiveLive) {
      return transformMessages([...effectiveLiveMessages])
    }
    if (
      !hasLoadedPersistedHistory &&
      hasUnrecoveredDetached &&
      activeDetachedRecovery
    ) {
      return [...activeDetachedRecovery.messages]
    }
    if (
      !hasLoadedPersistedHistory &&
      hasUnrecoveredUnobserved &&
      transformedUnobservedMessages.length > 0
    ) {
      return [...transformedUnobservedMessages]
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
        activeLiveBaseline,
        liveStartedAtMs
      )
    }
    if (hasUnrecoveredDetached && activeDetachedRecovery) {
      return mergePersistedAndLiveMessages(
        persistedMessages,
        activeDetachedRecovery.messages,
        activeDetachedRecovery.baseline,
        activeDetachedRecovery.startedAtMs
      )
    }
    if (
      hasUnrecoveredUnobserved &&
      unobservedSnapshot &&
      transformedUnobservedMessages.length > 0
    ) {
      return mergePersistedAndLiveMessages(
        persistedMessages,
        transformedUnobservedMessages,
        unobservedSnapshot.baseline,
        unobservedSnapshot.startedAtMs
      )
    }
    return persistedMessages
  }, [
    activeDetachedRecovery,
    activeLiveBaseline,
    chat,
    effectiveLiveMessages,
    hasEffectiveLive,
    hasUnrecoveredDetached,
    hasUnrecoveredUnobserved,
    liveStartedAtMs,
    hasLoadedPersistedHistory,
    persistedMessages,
    persistedSessionId,
    shouldOverlayLive,
    transformedUnobservedMessages,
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
