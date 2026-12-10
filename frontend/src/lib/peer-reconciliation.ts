import { isToolUIPart, type UIMessage } from "ai"

/** Persisted data part for an agent-to-agent peer message (never `role: user`). */
export const PEER_MESSAGE_DATA_PART_TYPE = "data-peer-message"

function isTerminalToolState(state: string): boolean {
  return state === "output-available" || state === "output-error"
}

type TextEntry = {
  kind: "text" | "reasoning"
  text: string
}

function sameTextEntry(a: TextEntry, b: TextEntry): boolean {
  return a.kind === b.kind && a.text === b.text
}

function matchesTailTextEntry(persisted: TextEntry, live: TextEntry): boolean {
  return (
    persisted.kind === live.kind &&
    (persisted.text === live.text || persisted.text.startsWith(live.text))
  )
}

function buildTextPrefixTable(
  entries: readonly TextEntry[],
  length: number
): number[] {
  const pi = new Array<number>(length).fill(0)
  for (let i = 1, matched = 0; i < length; i += 1) {
    while (matched > 0 && !sameTextEntry(entries[i], entries[matched])) {
      matched = pi[matched - 1]
    }
    if (sameTextEntry(entries[i], entries[matched])) {
      matched += 1
    }
    pi[i] = matched
  }
  return pi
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

/** Return the component-wise sum of two monotonic history baselines. */
export function addHistoryBaselines(
  a: HistoryBaseline,
  b: HistoryBaseline
): HistoryBaseline {
  return {
    texts: a.texts + b.texts,
    compactions: a.compactions + b.compactions,
    cancellations: a.cancellations + b.cancellations,
  }
}

/** Whether `actual` persisted history has caught up to every count in `target`. */
export function meetsHistoryBaseline(
  actual: HistoryBaseline,
  target: HistoryBaseline
): boolean {
  return (
    actual.texts >= target.texts &&
    actual.compactions >= target.compactions &&
    actual.cancellations >= target.cancellations
  )
}

/** Count persisted-equivalent baseline entries across live messages. */
export function countLiveMessagesBaseline(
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

function parseMessageCreatedAtMs(message: UIMessage): number | null {
  const metadata = message.metadata
  if (
    !metadata ||
    typeof metadata !== "object" ||
    !("created_at" in metadata)
  ) {
    return null
  }
  const raw = (metadata as { created_at?: unknown }).created_at
  if (typeof raw !== "string" || !raw) return null
  const parsed = Date.parse(raw)
  return Number.isFinite(parsed) ? parsed : null
}

/**
 * Count persisted assistant texts and markers strictly predating `cutoffMs`
 * using server-assigned `metadata.created_at` timestamps.
 */
export function countBaselineBeforeTimestamp(
  messages: readonly UIMessage[],
  cutoffMs: number
): HistoryBaseline {
  let texts = 0
  let compactions = 0
  let cancellations = 0
  for (const message of messages) {
    const createdAtMs = parseMessageCreatedAtMs(message)
    if (createdAtMs === null || createdAtMs >= cutoffMs) continue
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
  rawBaseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE,
  liveStartedAtMs?: number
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

  const base = normalizeBaseline(rawBaseline)
  const baseline =
    liveStartedAtMs !== undefined
      ? maxHistoryBaseline(
          base,
          countBaselineBeforeTimestamp(persisted, liveStartedAtMs)
        )
      : base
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
  const lastPersistedMsg = persisted.at(-1)
  const lastPersistedMs = lastPersistedMsg
    ? parseMessageCreatedAtMs(lastPersistedMsg)
    : null
  const dividerPrecedesLive =
    liveStartedAtMs === undefined ||
    lastPersistedMs === null ||
    lastPersistedMs <= liveStartedAtMs
  const endsWithDivider =
    dividerPrecedesLive && isPeerSubmissionDivider(lastPersistedMsg)
  const maxOverlap = Math.min(
    persistedTextSequence.length,
    endsWithDivider
      ? Math.max(0, liveTextSequence.length - 1)
      : liveTextSequence.length
  )
  let matchedLiveTextCount = 0
  if (maxOverlap > 0) {
    const prefixLen = maxOverlap - 1
    const pi = buildTextPrefixTable(liveTextSequence, prefixLen)

    // 1. Check whether the entire live sequence already appears contiguously
    // within this generation's persisted window (for example when an older
    // recovering generation's reply was checkpointed before a later turn
    // appended additional persisted text). Runs in O(P + L) time.
    if (
      !endsWithDivider &&
      liveTextSequence.length <= persistedTextSequence.length
    ) {
      const fullPrefixLen = liveTextSequence.length - 1
      const lastLive = liveTextSequence[fullPrefixLen]
      let matched = 0
      for (let i = 0; i < persistedTextSequence.length; i += 1) {
        const entry = persistedTextSequence[i]
        if (
          matched === fullPrefixLen &&
          matchesTailTextEntry(entry, lastLive)
        ) {
          matchedLiveTextCount = liveTextSequence.length
          break
        }
        if (fullPrefixLen === 0) continue
        if (matched === fullPrefixLen) {
          matched = pi[matched - 1]
        }
        while (
          matched > 0 &&
          !sameTextEntry(entry, liveTextSequence[matched])
        ) {
          matched = pi[matched - 1]
        }
        if (sameTextEntry(entry, liveTextSequence[matched])) {
          matched += 1
        }
      }
    }

    // 2. Otherwise match the longest prefix of live text/reasoning entries
    // against the suffix of `persistedTextSequence` in O(maxOverlap) time.
    if (matchedLiveTextCount === 0) {
      const prefixEnd = persistedTextSequence.length - 1
      const prefixStart = prefixEnd - prefixLen
      let suffixMatch = 0
      for (let i = prefixStart; i < prefixEnd; i += 1) {
        while (
          suffixMatch > 0 &&
          !sameTextEntry(
            persistedTextSequence[i],
            liveTextSequence[suffixMatch]
          )
        ) {
          suffixMatch = pi[suffixMatch - 1]
        }
        if (
          suffixMatch < prefixLen &&
          sameTextEntry(persistedTextSequence[i], liveTextSequence[suffixMatch])
        ) {
          suffixMatch += 1
        }
      }

      const lastPersisted = persistedTextSequence[prefixEnd]
      let candidate = suffixMatch
      while (true) {
        const candidateLive = liveTextSequence[candidate]
        if (
          candidateLive &&
          lastPersisted &&
          matchesTailTextEntry(lastPersisted, candidateLive)
        ) {
          matchedLiveTextCount = candidate + 1
          break
        }
        if (candidate === 0) break
        candidate = pi[candidate - 1]
      }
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
        const remainingCards = part.data.filter((item) => {
          if (
            !item ||
            typeof item !== "object" ||
            typeof (item as { tool_call_id?: unknown }).tool_call_id !==
              "string"
          ) {
            return true
          }
          const callId = (item as { tool_call_id: string }).tool_call_id
          // Drop stale live approval cards once persisted history already
          // carries that approval card OR a terminal result for the call
          // (for example when another tab approved and completed the call).
          return (
            !persistedApprovalIds.has(callId) &&
            persistedToolState.get(callId) !== "terminal"
          )
        })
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
  baseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE,
  liveStartedAtMs?: number
): UIMessage[] {
  return mergePersistedAndLive(
    persisted,
    liveMessages,
    baseline,
    liveStartedAtMs
  ).messages
}

/**
 * Whether `liveMessages` still contains parts (or newer terminal tool results)
 * not yet reflected in `persisted`.
 */
export function hasUncheckpointedLiveParts(
  persisted: readonly UIMessage[],
  liveMessages: readonly UIMessage[],
  baseline: number | HistoryBaseline = EMPTY_HISTORY_BASELINE,
  liveStartedAtMs?: number
): boolean {
  return mergePersistedAndLive(
    persisted,
    liveMessages,
    baseline,
    liveStartedAtMs
  ).hasUncheckpointedLive
}
