"use client"

import { type ChatStatus, isToolUIPart, type UIMessage } from "ai"
import { useEffect, useMemo, useState } from "react"
import type { ApprovalDecision } from "@/client"
import {
  getToolRunKey,
  isActivityPart,
  isHiddenInternalTool,
  isHiddenPart,
  isToolRunFoldable,
  MessageParts,
  PeerThreadPart,
  ToolRun,
  type ToolRunCall,
} from "@/components/chat/message-part"
import {
  Trace,
  TraceCollapsible,
  TraceCollapsibleContent,
  TraceCollapsibleTrigger,
  TraceLine,
  TraceTitle,
} from "@/components/ui/trace"
import {
  type ChatVerbosityPolicy,
  useChatVerbosityPolicy,
} from "@/hooks/use-chat-verbosity"
import { useLivePeerSessions } from "@/hooks/use-subagent-stream"
import { isUserPrompt } from "@/lib/chat"
import {
  collectTurnPeers,
  type PeerSessionSnapshot,
} from "@/lib/subagent-stream"

type ThreadMessage = Pick<UIMessage, "id" | "role" | "parts" | "metadata">

/** A thread split into user prompts and the agent turns that answer them. */
type ThreadBlock =
  | { kind: "prompt"; message: ThreadMessage; index: number }
  | {
      kind: "turn"
      messages: ThreadMessage[]
      /** Indexes of the turn's first and last messages in the thread. */
      startIndex: number
      endIndex: number
      /** When the prompt that started the turn was recorded. */
      startedAt: number | null
    }

/** When the runtime recorded a message, from history metadata. */
function getRecordedAt(message: ThreadMessage): number | null {
  const metadata = message.metadata
  if (
    metadata &&
    typeof metadata === "object" &&
    "created_at" in metadata &&
    typeof metadata.created_at === "string"
  ) {
    const time = Date.parse(metadata.created_at)
    return Number.isNaN(time) ? null : time
  }
  return null
}

/** When the message's last tool call returned, from history metadata. */
function getToolsCompletedAt(message: ThreadMessage): number | null {
  let latest: number | null = null
  for (const part of message.parts) {
    if (!isToolUIPart(part)) {
      continue
    }
    const completedAt = part.callProviderMetadata?.tracecat?.completed_at
    if (typeof completedAt !== "string") {
      continue
    }
    const time = Date.parse(completedAt)
    if (!Number.isNaN(time) && (latest === null || time > latest)) {
      latest = time
    }
  }
  return latest
}

/** Group the messages after each prompt into one agent turn. */
export function groupThread(messages: ThreadMessage[]): ThreadBlock[] {
  const blocks: ThreadBlock[] = []
  let startedAt: number | null = null
  for (const [index, message] of messages.entries()) {
    if (isUserPrompt(message)) {
      blocks.push({ kind: "prompt", message, index })
      startedAt = getRecordedAt(message)
      continue
    }
    const last = blocks.at(-1)
    if (last?.kind === "turn") {
      last.messages.push(message)
      last.endIndex = index
    } else {
      blocks.push({
        kind: "turn",
        messages: [message],
        startIndex: index,
        endIndex: index,
        startedAt,
      })
    }
  }
  return blocks
}

function formatDuration(ms: number): string {
  const seconds = Math.max(1, Math.round(ms / 1000))
  if (seconds < 60) {
    return `${seconds}s`
  }
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return rest ? `${minutes}m ${rest}s` : `${minutes}m`
}

const EMPTY_TOOL_CALL_IDS: ReadonlySet<string> = new Set()

type TurnSplit = { work: ThreadMessage[]; answer: ThreadMessage[] }

type ThreadEntry = {
  message: ThreadMessage
  part: ThreadMessage["parts"][number]
}

/** A message's drawn parts, one entry each, in thread order. */
function toEntries(messages: ThreadMessage[]): ThreadEntry[] {
  return messages.flatMap((message) =>
    message.parts
      .filter((part) => !isHiddenPart(part))
      .map((part) => ({ message, part }))
  )
}

/** Rejoin entries into messages, one per contiguous run of the same message. */
function regroup(slice: ThreadEntry[]): ThreadMessage[] {
  const grouped: ThreadMessage[] = []
  for (const { message, part } of slice) {
    const last = grouped.at(-1)
    if (last?.id === message.id) {
      last.parts.push(part)
    } else {
      grouped.push({ ...message, parts: [part] })
    }
  }
  return grouped
}

/** Messages drawn as is, or consecutive calls to one tool folded together. */
export type ThreadSegment =
  | { kind: "messages"; messages: ThreadMessage[] }
  | { kind: "tool-run"; toolName: string; messages: ThreadMessage[] }

/**
 * Fold two or more consecutive calls to the same tool into a run, across
 * message boundaries. Steps the level draws nothing for, like tool search,
 * stay inside a run instead of breaking it. Returns null when nothing folds,
 * so the messages draw unchanged.
 */
export function groupToolRuns(
  messages: ThreadMessage[],
  policy: ChatVerbosityPolicy,
  isFoldable: (
    part: ThreadMessage["parts"][number],
    message: ThreadMessage
  ) => boolean = () => true
): ThreadSegment[] | null {
  if (!policy.showSteps) {
    return null
  }
  const entries = toEntries(messages)
  const segments: ThreadSegment[] = []
  let plain: ThreadEntry[] = []
  let folded = false
  let i = 0
  while (i < entries.length) {
    const runKey = (entry: ThreadEntry) =>
      isFoldable(entry.part, entry.message) ? getToolRunKey(entry.part) : null
    const toolName = runKey(entries[i])
    let count = 1
    let last = i
    if (toolName !== null) {
      for (let j = i + 1; j < entries.length; j++) {
        const { part } = entries[j]
        if (isHiddenInternalTool(part, policy) || part.type === "reasoning") {
          continue
        }
        if (runKey(entries[j]) !== toolName) break
        count++
        last = j
      }
    }
    if (toolName === null || count < 2) {
      plain.push(entries[i])
      i++
      continue
    }
    if (plain.length > 0) {
      segments.push({ kind: "messages", messages: regroup(plain) })
      plain = []
    }
    segments.push({
      kind: "tool-run",
      toolName,
      messages: regroup(entries.slice(i, last + 1)),
    })
    folded = true
    i = last + 1
  }
  if (!folded) {
    return null
  }
  if (plain.length > 0) {
    segments.push({ kind: "messages", messages: regroup(plain) })
  }
  return segments
}

/**
 * Split a finished turn at its last step: the steps and any interim text go
 * in the work, and what follows (the answer, approvals, markers) stays out.
 * Returns null when the turn ran no tools or asked for approval, so it shows
 * as is.
 */
function splitFinishedTurn(messages: ThreadMessage[]): TurnSplit | null {
  const entries = toEntries(messages)
  // An approval card must stay in view, and the wait would inflate the time.
  if (entries.some(({ part }) => part.type === "data-approval-request")) {
    return null
  }
  const lastStep = entries.findLastIndex(({ part }) => isActivityPart(part))
  const workEntries = entries.slice(0, lastStep + 1)
  if (!workEntries.some(({ part }) => isToolUIPart(part))) {
    return null
  }
  return {
    work: regroup(workEntries),
    answer: regroup(entries.slice(lastStep + 1)),
  }
}

type AgentTurnProps = {
  messages: ThreadMessage[]
  startedAt: number | null
  status?: ChatStatus
  /** Whether the turn is still streaming. Live turns draw every step. */
  isLive: boolean
  /** Whether a later prompt follows this turn. */
  isSuperseded?: boolean
  lastMessageId?: string
  cancelledMessageIds?: ReadonlySet<string>
  interruptedToolCallIds?: ReadonlySet<string>
  /** Resolves with the tool call IDs whose decisions it sent. */
  onSubmitApprovals?: (decisions: ApprovalDecision[]) => Promise<string[]>
  /** Name who sent each message that joined the turn; shared sessions only. */
  showAuthor?: boolean
  currentUserId?: string | null
}

/**
 * The agent's answer to one prompt. Once it finishes, the steps fold into a
 * single "Worked for" line above the answer. A turn watched live stays open
 * until the next prompt, so finishing doesn't pull its steps out of view.
 */
export function AgentTurn({
  messages,
  startedAt,
  status,
  isLive,
  isSuperseded = false,
  lastMessageId,
  cancelledMessageIds,
  interruptedToolCallIds,
  onSubmitApprovals,
  showAuthor = false,
  currentUserId = null,
}: AgentTurnProps) {
  const policy = useChatVerbosityPolicy()
  const { foldFinishedTurns } = policy
  const livePeers = useLivePeerSessions()
  // Track peers observed actively streaming during this turn so finished
  // recovering sessions from an earlier turn never appear as running in an
  // unrelated later turn, while this turn keeps its own unanchored or anchored
  // peers mounted across disconnects (`status === "error"`) and settlement.
  const [seenActivePeers, setSeenActivePeers] = useState<ReadonlySet<string>>(
    () => new Set()
  )
  const attachLivePeers = isLive || !isSuperseded
  useEffect(() => {
    if (!attachLivePeers) return
    const missing = livePeers
      .filter((peer) => !peer.closed)
      .map((peer) => peer.sessionId.toLowerCase())
      .filter((id) => !seenActivePeers.has(id))
    if (missing.length === 0) return
    setSeenActivePeers((prev) => {
      const next = new Set(prev)
      for (const id of missing) next.add(id)
      return next
    })
  }, [attachLivePeers, livePeers, seenActivePeers])
  const anchoredSessionIds = useMemo(
    () =>
      new Set(
        collectTurnPeers(messages, []).map((peer) =>
          peer.sessionId.toLowerCase()
        )
      ),
    [messages]
  )
  const turnPeers = useMemo(() => {
    let attached: readonly PeerSessionSnapshot[] = []
    if (isLive) {
      attached = livePeers.filter((peer) => !peer.closed)
    } else if (!isSuperseded) {
      attached = livePeers.filter((peer) => {
        if (!peer.closed) return true
        const id = peer.sessionId.toLowerCase()
        return seenActivePeers.has(id) || anchoredSessionIds.has(id)
      })
    }
    return collectTurnPeers(messages, attached)
  }, [
    anchoredSessionIds,
    isLive,
    isSuperseded,
    livePeers,
    messages,
    seenActivePeers,
  ])
  const split =
    isLive || !foldFinishedTurns ? null : splitFinishedTurn(messages)
  const [open, setOpen] = useState(false)
  const [previous, setPrevious] = useState({ isLive, isSuperseded })
  if (previous.isLive !== isLive || previous.isSuperseded !== isSuperseded) {
    setPrevious({ isLive, isSuperseded })
    if (previous.isLive && !isLive && !isSuperseded) {
      setOpen(true)
    }
    if (!previous.isSuperseded && isSuperseded) {
      setOpen(false)
    }
  }

  // Each thought is its own history row, so it took as long as the gap since
  // the row or tool result before it.
  const reasoningSeconds = new Map<string, number>()
  let previousAt = startedAt
  for (const message of messages) {
    const recordedAt = getRecordedAt(message)
    if (
      recordedAt !== null &&
      previousAt !== null &&
      recordedAt > previousAt &&
      message.parts.some((part) => part.type === "reasoning")
    ) {
      reasoningSeconds.set(
        message.id,
        Math.max(1, Math.round((recordedAt - previousAt) / 1000))
      )
    }
    previousAt = recordedAt ?? previousAt
    const toolsCompletedAt = getToolsCompletedAt(message)
    if (
      toolsCompletedAt !== null &&
      (previousAt === null || toolsCompletedAt > previousAt)
    ) {
      previousAt = toolsCompletedAt
    }
  }

  function renderMessages(group: ThreadMessage[], keySuffix: string) {
    const segments = groupToolRuns(group, policy, (part, message) =>
      isToolRunFoldable(
        part,
        cancelledMessageIds?.has(message.id) ?? false,
        interruptedToolCallIds ?? EMPTY_TOOL_CALL_IDS
      )
    )
    if (!segments) {
      return renderSlices(group, keySuffix)
    }
    return segments.map((segment, segmentIdx) => {
      const segmentKey = `${keySuffix}-${segmentIdx}`
      if (segment.kind === "messages") {
        return renderSlices(segment.messages, segmentKey)
      }
      const calls: ToolRunCall[] = segment.messages.flatMap((message) =>
        message.parts.filter(isToolUIPart).map((part) => ({
          part,
          turnCancelled: cancelledMessageIds?.has(message.id) ?? false,
        }))
      )
      return (
        <ToolRun
          key={`${segment.messages[0].id}-run-${segmentKey}`}
          calls={calls.filter(({ part }) => getToolRunKey(part) !== null)}
          interruptedToolCallIds={interruptedToolCallIds}
        >
          {renderSlices(segment.messages, segmentKey)}
        </ToolRun>
      )
    })
  }

  function renderSlices(group: ThreadMessage[], keySuffix: string) {
    // Live and persisted copies of a turn can share a message id.
    return group.map((message, messageIdx) => (
      <MessageParts
        key={`${message.id}-${keySuffix}-${messageIdx}`}
        message={message}
        status={status}
        isLastMessage={message.id === lastMessageId}
        turnCancelled={cancelledMessageIds?.has(message.id)}
        interruptedToolCallIds={interruptedToolCallIds}
        onSubmitApprovals={onSubmitApprovals}
        reasoningSeconds={reasoningSeconds.get(message.id)}
        showAuthor={showAuthor}
        currentUserId={currentUserId}
      />
    ))
  }

  const peerThreads =
    turnPeers.length > 0 ? (
      <Trace className="py-1" data-testid="peer-threads">
        {turnPeers.map((peer) => (
          <PeerThreadPart
            key={peer.sessionId}
            peer={peer}
            turnLive={isLive}
            onSubmitApprovals={onSubmitApprovals}
            defaultOpen={policy.expandSteps}
          />
        ))}
      </Trace>
    ) : null

  if (!split) {
    return (
      <>
        {renderMessages(messages, "all")}
        {peerThreads}
      </>
    )
  }

  // Cancel and compaction markers carry no timestamp, and a tool's result can
  // land after every recorded row.
  const times = messages
    .flatMap((message) => [
      getRecordedAt(message),
      getToolsCompletedAt(message),
    ])
    .filter((time): time is number => time !== null)
  const endedAt = times.length > 0 ? Math.max(...times) : null
  const title =
    startedAt !== null && endedAt !== null && endedAt > startedAt
      ? `Worked for ${formatDuration(endedAt - startedAt)}`
      : "Worked"
  return (
    <>
      <Trace>
        <TraceCollapsible open={open} onOpenChange={setOpen}>
          <div className="border-b pb-2">
            <TraceCollapsibleTrigger>
              <TraceLine>
                <TraceTitle>{title}</TraceTitle>
              </TraceLine>
            </TraceCollapsibleTrigger>
          </div>
          <TraceCollapsibleContent
            animated
            className="ml-0 space-y-2 border-l-0 pl-0 text-foreground"
          >
            {renderMessages(split.work, "work")}
          </TraceCollapsibleContent>
        </TraceCollapsible>
      </Trace>
      {peerThreads}
      <div className="mt-2">{renderMessages(split.answer, "answer")}</div>
    </>
  )
}
