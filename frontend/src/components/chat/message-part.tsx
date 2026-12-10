"use client"

import {
  type ChatStatus,
  type DynamicToolUIPart,
  getToolName,
  isToolUIPart,
  type ToolUIPart,
  type UIDataTypes,
  type UIMessage,
  type UIMessagePart,
  type UITools,
} from "ai"
import {
  CircleAlertIcon,
  CircleCheckIcon,
  LoaderCircleIcon,
  MousePointerClickIcon,
  TerminalIcon,
} from "lucide-react"
import { memo, type ReactNode, useEffect, useMemo, useRef } from "react"
import type { ApprovalDecision } from "@/client"
import { Message, MessageContent } from "@/components/ai-elements/message"
import {
  Reasoning,
  ReasoningContent,
  ReasoningTrigger,
} from "@/components/ai-elements/reasoning"
import {
  Tool,
  ToolContent,
  ToolHeader,
  ToolInput,
  ToolOutput,
  type ToolPart,
  type ToolState,
  ToolTerminalOutput,
  type ToolVerbs,
} from "@/components/ai-elements/tool"
import { ApprovalRequestPart } from "@/components/chat/approval-request-part"
import { AgentReplyText } from "@/components/chat/artifact-mention"
import {
  PeerMessagePart,
  PeerNoticeLine,
} from "@/components/chat/peer-thread-part"
import {
  getResourceToolDisplay,
  ResourceToolName,
  type ResourceToolNames,
  useResourceToolNames,
} from "@/components/chat/resource-tool-display"
import { SmoothResponse } from "@/components/chat/smooth-response"
import { UserBubble } from "@/components/chat/user-bubble"
import { getIcon } from "@/components/icons"
import { Button } from "@/components/ui/button"
import {
  Trace,
  TraceDescription,
  TraceIcon,
  TraceLine,
  type TraceStatus,
  TraceTitle,
} from "@/components/ui/trace"
import {
  type ChatVerbosityPolicy,
  useChatVerbosityPolicy,
} from "@/hooks/use-chat-verbosity"
import { useSubagentTranscript } from "@/hooks/use-subagent-stream"
import {
  CANCELLED_DATA_PART_TYPE,
  CHANNEL_MESSAGE_DATA_PART_TYPE,
  type CompactionData,
  collectInterruptedToolCallIds,
  getChannelMessageData,
  getCompactionData,
  getMessageAuthorId,
  getMessageAuthorName,
  getToolDenial,
  getUserMessageData,
  isApprovalCardArray,
  isInterruptArtifactError,
  isUserPrompt,
  type MessageActor,
  type ToolDenial,
  USER_MESSAGE_DATA_PART_TYPE,
} from "@/lib/chat"
import {
  getSubagentSessionId,
  PEER_LIST_TOOL_NAME,
  PEER_MESSAGE_DATA_PART_TYPE,
  PEER_NOTICE_DATA_PART_TYPE,
  PEER_OUTPUT_TOOL_NAME,
  PEER_SEND_TOOL_NAME,
  PEER_SPAWN_TOOL_NAME,
  type PeerThreadDescriptor,
  parsePeerMessageData,
  parsePeerNoticeData,
  SUBAGENT_TOOL_NAME,
} from "@/lib/subagent-stream"
import { reconstructActionType } from "@/lib/utils"
import { ARTIFACT_DATA_PART_TYPE } from "@/types/workspace-chat-artifacts"

const AGENT_TOOL_NAMES = new Set(["Agent", "Task"])
const AGENT_TOOL_TARGET_KEYS = ["subagent_type", "agent_type", "type", "name"]
const AGENT_TOOL_NESTED_INPUT_KEYS = ["args", "input", "tool_input"]

const TOOL_ICON_PROPS = { className: "size-5 p-[3px]" } as const

const EMPTY_INTERRUPTED_TOOL_CALL_IDS: ReadonlySet<string> = new Set()

type MessagePartProps = {
  part: UIMessagePart<UIDataTypes, UITools>
  partIdx: number
  id: string
  role: UIMessage["role"]
  status?: ChatStatus
  isLastMessage: boolean
  turnCancelled?: boolean
  /**
   * Tool call IDs the backend marked as aborted by a user interrupt
   * (structured metadata from the data-cancelled part).
   */
  interruptedToolCallIds?: ReadonlySet<string>
  /** Resolves with the tool call IDs whose decisions it sent. */
  onSubmitApprovals?: (decisions: ApprovalDecision[]) => Promise<string[]>
  /** How long a reloaded thought took, from history timestamps. */
  reasoningSeconds?: number
  /** Who sent a user message, when recorded. */
  author?: MessageActor | null
  /** The viewer wrote this user message. */
  own?: boolean
}

type DerivedToolState = {
  state: ToolState
  errorText: unknown
  isInterrupted: boolean
  denial: ToolDenial | null
}

/**
 * The display state of a tool call. Servers can encode validation feedback in
 * `output` rather than `errorText`, and a stopped turn turns pending or
 * SDK-aborted calls into interruptions rather than errors.
 */
function deriveToolState(
  part: ToolPart,
  turnCancelled: boolean,
  interruptedToolCallIds: ReadonlySet<string>
): DerivedToolState {
  const partErrorText =
    part.state === "output-error" ? part.errorText : undefined
  const errorText = partErrorText ?? asInputRecord(part.output)?.errorText
  // The backend reports aborted calls as structured metadata, which applies
  // even when the cancelled marker landed in a different message. The
  // state/error-text heuristics are a fallback for older histories and still
  // require the turn-level flag.
  const isPendingState =
    part.state === "input-streaming" || part.state === "input-available"
  const isInterrupted =
    interruptedToolCallIds.has(part.toolCallId) ||
    (turnCancelled &&
      (isPendingState ||
        (typeof errorText === "string" && isInterruptArtifactError(errorText))))
  if (isInterrupted) {
    return {
      state: "output-interrupted",
      errorText,
      isInterrupted,
      denial: null,
    }
  }
  // A denied call's result is error text for the model; show the denial.
  const denial = getToolDenial(part)
  if (denial) {
    return { state: "output-denied", errorText, isInterrupted, denial }
  }
  if (errorText) {
    return { state: "output-error", errorText, isInterrupted, denial }
  }
  return { state: part.state, errorText, isInterrupted, denial }
}

export function MessagePart({
  part,
  partIdx,
  id,
  role,
  status,
  isLastMessage,
  turnCancelled = false,
  interruptedToolCallIds = EMPTY_INTERRUPTED_TOOL_CALL_IDS,
  onSubmitApprovals,
  reasoningSeconds,
  author = null,
  own = false,
}: MessagePartProps) {
  const { expandSteps } = useChatVerbosityPolicy()
  const resourceToolNames = useResourceToolNames()
  // Steps remount on a level change, since defaultOpen applies only on mount.
  const stepKey = `${id}-${partIdx}-${expandSteps ? "open" : "folded"}`

  if (part.type === CANCELLED_DATA_PART_TYPE) {
    return (
      <div key={`${id}-${partIdx}`} className="w-full py-2">
        <span className="text-xs text-muted-foreground">Interrupted</span>
        <div className="mt-2 border-t" />
      </div>
    )
  }

  if (part.type === "data-approval-request") {
    const payload = part.data
    const approvals = isApprovalCardArray(payload) ? payload : []
    return (
      <ApprovalRequestPart
        key={`${id}-${partIdx}`}
        approvals={approvals}
        onSubmit={onSubmitApprovals}
        // The stream closes only once the approval rows are saved.
        canSubmit={status !== "streaming" && status !== "submitted"}
      />
    )
  }

  if (part.type === "data-compaction") {
    const compaction = getCompactionData(part.data)
    const {
      label,
      icon,
      status: lineStatus,
    } = getCompactionStatus(compaction.phase)
    return (
      <Trace key={`${id}-${partIdx}`}>
        <TraceLine status={lineStatus}>
          <TraceIcon>{icon}</TraceIcon>
          <TraceTitle>{label}</TraceTitle>
          {typeof compaction.pre_tokens === "number" && (
            <TraceDescription>
              {compaction.pre_tokens.toLocaleString()} tokens
            </TraceDescription>
          )}
        </TraceLine>
      </Trace>
    )
  }

  if (part.type === PEER_NOTICE_DATA_PART_TYPE) {
    const notice = parsePeerNoticeData("data" in part ? part.data : null)
    if (!notice) return null
    return <PeerNoticeLine key={`${id}-${partIdx}`} notice={notice} />
  }

  if (part.type === PEER_MESSAGE_DATA_PART_TYPE) {
    const peerMessage = parsePeerMessageData("data" in part ? part.data : null)
    if (!peerMessage) return null
    return <PeerMessagePart key={`${id}-${partIdx}`} message={peerMessage} />
  }

  if (part.type === USER_MESSAGE_DATA_PART_TYPE) {
    const message = getUserMessageData(part.data)
    if (!message) return null
    return (
      <UserBubble
        key={`${id}-${partIdx}`}
        text={message.text}
        channelMessage={message.channelMessage}
        author={author}
        own={own}
      />
    )
  }

  if (part.type === CHANNEL_MESSAGE_DATA_PART_TYPE) {
    const channelMessage = getChannelMessageData(part.data)
    if (!channelMessage) return null
    return (
      <UserBubble
        key={`${id}-${partIdx}`}
        text={channelMessage.text}
        channelMessage={channelMessage}
        author={author}
        own={own}
      />
    )
  }

  if (part.type === "text" && role === "user") {
    return (
      <UserBubble
        key={`${id}-${partIdx}`}
        text={part.text}
        channelMessage={null}
        author={author}
        own={own}
      />
    )
  }

  if (part.type === "text") {
    const animate = status === "streaming" && isLastMessage
    return (
      <Message key={`${id}-${partIdx}`} from={role}>
        <MessageContent variant="flat">
          {role === "assistant" ? (
            <AgentReplyText text={part.text} animate={animate} />
          ) : (
            <SmoothResponse text={part.text} animate={animate} />
          )}
        </MessageContent>
      </Message>
    )
  }

  if (part.type === "reasoning") {
    return (
      <Reasoning
        key={stepKey}
        className="w-full"
        defaultOpen={expandSteps}
        duration={reasoningSeconds}
        isEmpty={part.text.length === 0}
        isStreaming={
          status === "streaming" && isLastMessage && part.state !== "done"
        }
      >
        <ReasoningTrigger />
        <ReasoningContent>{part.text}</ReasoningContent>
      </Reasoning>
    )
  }

  if (isToolUIPart(part)) {
    const toolName = reconstructActionType(getToolName(part))
    const { state, errorText, isInterrupted, denial } = deriveToolState(
      part,
      turnCancelled,
      interruptedToolCallIds
    )
    if (toolName === SUBAGENT_TOOL_NAME) {
      return (
        <SubagentToolPart
          key={stepKey}
          part={part}
          state={state}
          errorText={errorText}
          defaultOpen={expandSteps}
        />
      )
    }
    const display = getToolDisplay(toolName, part.input, resourceToolNames)
    const visibleErrorText =
      typeof errorText === "string" ? errorText : undefined
    let content: ReactNode
    if (isInterrupted) {
      content = (
        <div className="text-[11px] text-muted-foreground">
          Stopped before completion
        </div>
      )
    } else if (denial) {
      content = (
        <div className="text-[11px] text-muted-foreground">
          {denial.reason ?? "Denied by user"}
        </div>
      )
    } else if (display.isCommand) {
      content = (
        <ToolTerminalOutput output={part.output} errorText={visibleErrorText} />
      )
    } else {
      content = <ToolOutput output={part.output} errorText={visibleErrorText} />
    }
    return (
      <Tool key={stepKey} defaultOpen={expandSteps}>
        <ToolHeader
          title={display.title}
          verbs={display.verbs}
          state={state}
          icon={display.icon}
        />
        <ToolContent>
          {display.fullCommand ? (
            <pre className="whitespace-pre-wrap break-words font-mono text-xs text-muted-foreground">
              {display.fullCommand}
            </pre>
          ) : null}
          {display.isResourceTool ? (
            <ResourceToolName toolName={toolName} />
          ) : null}
          {display.isCommand ? null : <ToolInput input={part.input} />}
          {content}
        </ToolContent>
      </Tool>
    )
  }

  return null
}

type MessagePartsProps = Omit<
  MessagePartProps,
  "part" | "partIdx" | "id" | "role" | "author" | "own"
> & {
  message: Pick<UIMessage, "id" | "role" | "parts" | "metadata">
  /** Label web prompts with their author; only shared sessions need it. */
  showAuthor?: boolean
  /** The viewer's user ID, so their own messages drop the avatar. */
  currentUserId?: string | null
}

type IndexedPart = { part: UIMessage["parts"][number]; partIdx: number }

type PartGroup =
  | { kind: "activity"; parts: IndexedPart[] }
  | { kind: "content"; part: IndexedPart }

/** Steps an agent takes on the way to a response, drawn as a Trace. */
export function isActivityPart(part: UIMessage["parts"][number]): boolean {
  return (
    part.type === "reasoning" ||
    part.type === "data-compaction" ||
    part.type === PEER_NOTICE_DATA_PART_TYPE ||
    isToolUIPart(part)
  )
}

/** Parts that render nothing, or that the message draws elsewhere. */
export function isHiddenPart(part: UIMessage["parts"][number]): boolean {
  return (
    part.type === "step-start" ||
    part.type === "source-url" ||
    part.type === ARTIFACT_DATA_PART_TYPE
  )
}

/** Fold consecutive activity parts into runs, keeping content parts apart. */
function groupParts(parts: UIMessage["parts"]): PartGroup[] {
  const groups: PartGroup[] = []
  for (const [partIdx, part] of parts.entries()) {
    if (isHiddenPart(part)) {
      continue
    }
    if (!isActivityPart(part)) {
      groups.push({ kind: "content", part: { part, partIdx } })
      continue
    }
    const last = groups.at(-1)
    if (last?.kind === "activity") {
      last.parts.push({ part, partIdx })
    } else {
      groups.push({ kind: "activity", parts: [{ part, partIdx }] })
    }
  }
  return groups
}

/**
 * Whether a step stays visible at minimal verbosity: only failures do, so the
 * chat shows answers, approvals, and errors.
 */
function isNotableActivity(
  part: UIMessage["parts"][number],
  turnCancelled: boolean,
  interruptedToolCallIds: ReadonlySet<string>
): boolean {
  if (part.type === "data-compaction") {
    return getCompactionData(part.data).phase === "failed"
  }
  if (part.type === PEER_NOTICE_DATA_PART_TYPE) {
    const notice = parsePeerNoticeData("data" in part ? part.data : null)
    return notice !== null && notice.status !== "completed"
  }
  if (isToolUIPart(part)) {
    return (
      deriveToolState(part, turnCancelled, interruptedToolCallIds).state ===
      "output-error"
    )
  }
  return false
}

/** Harness plumbing that only the verbose level draws. */
const INTERNAL_TOOL_NAMES = new Set(["ToolSearch"])

function isInternalTool(part: UIMessage["parts"][number]): boolean {
  return isToolUIPart(part) && INTERNAL_TOOL_NAMES.has(getToolName(part))
}

function visibleActivity(
  parts: IndexedPart[],
  policy: ChatVerbosityPolicy,
  turnCancelled: boolean,
  interruptedToolCallIds: ReadonlySet<string>
): IndexedPart[] {
  if (!policy.showSteps) {
    return parts.filter(({ part }) =>
      isNotableActivity(part, turnCancelled, interruptedToolCallIds)
    )
  }
  if (policy.showInternalTools) {
    return parts
  }
  return parts.filter(({ part }) => !isInternalTool(part))
}

/** A step the verbosity level draws nothing for, such as tool search. */
export function isHiddenInternalTool(
  part: UIMessage["parts"][number],
  policy: ChatVerbosityPolicy
): boolean {
  return !policy.showInternalTools && isInternalTool(part)
}

/** The tool a step calls, when repeated calls to it can fold into one line. */
export function getToolRunKey(part: UIMessage["parts"][number]): string | null {
  if (!isToolUIPart(part) || isInternalTool(part)) {
    return null
  }
  const toolName = reconstructActionType(getToolName(part))
  if (toolName === SUBAGENT_TOOL_NAME || toolName === PEER_SPAWN_TOOL_NAME) {
    return null
  }
  return toolName
}

/**
 * Whether a call can fold into a run. Calls waiting on or answered by a
 * decision, and calls a stop interrupted, stay on their own line.
 */
export function isToolRunFoldable(
  part: UIMessage["parts"][number],
  turnCancelled: boolean,
  interruptedToolCallIds: ReadonlySet<string>
): boolean {
  if (!isToolUIPart(part)) {
    return false
  }
  const { state } = deriveToolState(part, turnCancelled, interruptedToolCallIds)
  return (
    state !== "approval-requested" &&
    state !== "approval-responded" &&
    state !== "output-denied" &&
    state !== "output-interrupted"
  )
}

/** One tool call in a run, with whether its turn was cancelled. */
export type ToolRunCall = { part: ToolPart; turnCancelled: boolean }

/** The run's state: any call in flight, else any failure, else the last call's. */
function getToolRunState(
  calls: ToolRunCall[],
  interruptedToolCallIds: ReadonlySet<string>
): ToolState {
  const states = calls.map(
    ({ part, turnCancelled }) =>
      deriveToolState(part, turnCancelled, interruptedToolCallIds).state
  )
  return (
    states.find(
      (state) => state === "input-streaming" || state === "input-available"
    ) ??
    states.find((state) => state === "output-error") ??
    states[states.length - 1]
  )
}

/**
 * Consecutive calls to the same tool, folded into one line that expands into
 * each call. Folded by default; the verbose level opens it.
 */
export function ToolRun({
  calls,
  interruptedToolCallIds = EMPTY_INTERRUPTED_TOOL_CALL_IDS,
  children,
}: {
  calls: ToolRunCall[]
  interruptedToolCallIds?: ReadonlySet<string>
  children: ReactNode
}) {
  const { expandSteps } = useChatVerbosityPolicy()
  const resourceToolNames = useResourceToolNames()
  const toolName = reconstructActionType(getToolName(calls[0].part))
  const display = getToolDisplay(toolName, undefined, resourceToolNames)
  return (
    <Trace className="py-1">
      <Tool
        key={expandSteps ? "open" : "folded"}
        defaultOpen={expandSteps}
        data-testid="tool-run"
      >
        <ToolHeader
          title={display.title || toolName}
          verbs={display.verbs}
          state={getToolRunState(calls, interruptedToolCallIds)}
          icon={display.icon}
          count={calls.length}
        />
        <ToolContent className="ml-0 space-y-0 border-l-0 pl-6">
          {children}
        </ToolContent>
      </Tool>
    </Trace>
  )
}

/**
 * One message's parts. Text, approvals, and markers render in place; the
 * agent's steps between them fold into a Trace whose detail follows the
 * agent verbosity preference.
 */
export function MessageParts({
  message,
  status,
  isLastMessage,
  turnCancelled = false,
  interruptedToolCallIds = EMPTY_INTERRUPTED_TOOL_CALL_IDS,
  onSubmitApprovals,
  reasoningSeconds,
  showAuthor = false,
  currentUserId = null,
}: MessagePartsProps) {
  const policy = useChatVerbosityPolicy()
  const groups = useMemo(() => groupParts(message.parts), [message.parts])

  function renderPart({ part, partIdx }: IndexedPart) {
    const sender = partSender(part, message)
    const author = showAuthor ? webActor(sender) : null
    const own =
      showAuthor &&
      currentUserId !== null &&
      getMessageAuthorId(sender) === currentUserId
    return (
      <MemoizedMessagePart
        key={`${message.id}-${part.type}-${partIdx}`}
        part={part}
        partIdx={partIdx}
        id={message.id}
        role={message.role}
        status={status}
        isLastMessage={isLastMessage}
        turnCancelled={turnCancelled}
        interruptedToolCallIds={interruptedToolCallIds}
        onSubmitApprovals={onSubmitApprovals}
        reasoningSeconds={reasoningSeconds}
        author={author}
        own={own}
      />
    )
  }

  return groups.map((group) => {
    if (group.kind === "content") {
      return renderPart(group.part)
    }
    const shown = visibleActivity(
      group.parts,
      policy,
      turnCancelled,
      interruptedToolCallIds
    )
    if (shown.length === 0) {
      return null
    }
    return (
      <Trace
        key={`${message.id}-activity-${group.parts[0].partIdx}`}
        className="py-1"
      >
        {shown.map(renderPart)}
      </Trace>
    )
  })
}

/** A single running line, for an agent that has not drawn anything yet. */
export function RunningLine({ label }: { label: string }) {
  return (
    <TraceLine status="running" data-testid="agent-running-line">
      <TraceTitle>{label}</TraceTitle>
    </TraceLine>
  )
}

type ThreadParts = readonly Pick<UIMessage, "role" | "parts">[]

/**
 * Whether a turn in progress has nothing streaming in view: no text,
 * thinking, tool input, or compaction drawing, and no approval to answer.
 */
export function isAwaitingOutput(
  status: ChatStatus | undefined,
  messages: ThreadParts
): boolean {
  if (status === "submitted") return true
  if (status !== "streaming") return false
  const lastMessage = messages.at(-1)
  if (!lastMessage || lastMessage.role !== "assistant") return true
  const lastPart = lastMessage.parts.at(-1)
  if (!lastPart) return true
  if (lastPart.type === "data-approval-request") return false
  const isStreamingVisual =
    (lastPart.type === "text" && lastPart.text.length > 0) ||
    // An open thought draws its own thinking line, even before any text.
    (lastPart.type === "reasoning" &&
      (lastPart.text.length > 0 || lastPart.state !== "done")) ||
    (isToolUIPart(lastPart) && lastPart.state === "input-streaming") ||
    // A finished compaction has no spinner, so the line returns after it.
    (lastPart.type === "data-compaction" &&
      getCompactionData(lastPart.data).phase === "started")
  return !isStreamingVisual
}

/**
 * The line a turn in progress draws below the thread: "Thinking..." until
 * something shows, or "Working..." while steps run that the level hides.
 * Reads the whole thread, so merged continuation messages still count.
 */
export function getRunningLineLabel(
  status: ChatStatus | undefined,
  messages: ThreadParts,
  policy: ChatVerbosityPolicy
): string | null {
  if (policy.showSteps) {
    const lastPart = messages.at(-1)?.parts.at(-1)
    // A running tool line already shows progress, unless the level hides it.
    const isRunningToolInView =
      status === "streaming" &&
      lastPart !== undefined &&
      isToolUIPart(lastPart) &&
      lastPart.state === "input-available" &&
      (policy.showInternalTools || !isInternalTool(lastPart))
    if (isRunningToolInView) return null
    // A sent approval's row already shows the call running.
    if (lastPart?.type === "data-approval-request") return null
    // A hidden tool draws nothing, even while its input streams.
    const isHiddenToolLast =
      status === "streaming" &&
      lastPart !== undefined &&
      isToolUIPart(lastPart) &&
      !policy.showInternalTools &&
      isInternalTool(lastPart)
    if (isHiddenToolLast) return "Thinking..."
    return isAwaitingOutput(status, messages) ? "Thinking..." : null
  }
  if (status === "submitted") return "Thinking..."
  if (status !== "streaming") return null
  const lastPart = messages.at(-1)?.parts.at(-1)
  if (lastPart?.type === "data-approval-request") return null
  if (lastPart?.type === "text" && lastPart.text.length > 0) return null
  const turnStart = messages.findLastIndex(isUserPrompt) + 1
  const turnHasSteps = messages
    .slice(turnStart)
    .some(({ parts }) => parts.some(isActivityPart))
  return turnHasSteps ? "Working..." : "Thinking..."
}

/** The running line for a live thread, at the surrounding verbosity. */
export function AgentRunningLine({
  status,
  messages,
}: {
  status: ChatStatus | undefined
  messages: ThreadParts
}) {
  const label = getRunningLineLabel(status, messages, useChatVerbosityPolicy())
  if (!label) {
    return null
  }
  return (
    <Trace>
      <RunningLine label={label} />
    </Trace>
  )
}

/** Label, icon, and line status for a compaction. A missing phase means completed. */
function getCompactionStatus(phase: CompactionData["phase"]): {
  label: string
  icon: ReactNode
  status: TraceStatus | undefined
} {
  switch (phase) {
    case "started":
      return {
        label: "Compacting conversation",
        icon: <LoaderCircleIcon className="animate-spin" />,
        status: "running",
      }
    case "failed":
      return {
        label: "Compaction failed",
        icon: <CircleAlertIcon />,
        status: "error",
      }
    default:
      return {
        label: "Compacted conversation",
        icon: <CircleCheckIcon />,
        status: undefined,
      }
  }
}

function getNonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null
}

/**
 * Card for a `subagent` tool call: the child's alias, its task, a status, and
 * the child session's transcript (live while streaming, persisted once done).
 * Read-only: child approvals and input are not handled here.
 */
function SubagentToolPart({
  part,
  state,
  errorText,
  defaultOpen,
}: {
  part: ToolUIPart | DynamicToolUIPart
  state: ToolState
  errorText?: unknown
  defaultOpen: boolean
}) {
  const input = asInputRecord(part.input)
  const alias = getNonEmptyString(input?.alias) ?? "Subagent"
  const task = getNonEmptyString(input?.task)
  // Live failures wrap the child result in errorText; its output is the reason.
  const errorMessage =
    typeof errorText === "string"
      ? errorText
      : getNonEmptyString(asInputRecord(errorText)?.output)
  // A preliminary output only links the child session; the child is running.
  const isPreliminary =
    part.state === "output-available" && part.preliminary === true
  const cardState = isPreliminary ? "input-available" : state
  const finished =
    cardState !== "input-streaming" && cardState !== "input-available"

  // Error outputs may drop the session id the preliminary output carried, so
  // keep the last one seen for this card.
  const outputSessionId =
    getSubagentSessionId(part.output) ?? getSubagentSessionId(errorText)
  const lastSessionIdRef = useRef<string | null>(null)
  useEffect(() => {
    if (outputSessionId) {
      lastSessionIdRef.current = outputSessionId
    }
  }, [outputSessionId])
  const sessionId = outputSessionId ?? lastSessionIdRef.current

  return (
    // A running subagent opens so its steps stream in view.
    <Tool defaultOpen={defaultOpen || !finished}>
      <ToolHeader
        title={alias}
        state={cardState}
        icon={
          <MousePointerClickIcon className="size-4 text-muted-foreground" />
        }
      />
      <ToolContent>
        {task ? (
          <p className="line-clamp-3 whitespace-pre-wrap text-xs text-muted-foreground">
            {task}
          </p>
        ) : null}
        <SubagentTranscript sessionId={sessionId} finished={finished} />
        {cardState === "output-interrupted" ? (
          <div className="text-[11px] text-muted-foreground">
            Stopped before completion
          </div>
        ) : null}
        {cardState === "output-error" ? (
          <ToolOutput
            output={undefined}
            errorText={errorMessage || "Subagent failed"}
          />
        ) : null}
      </ToolContent>
    </Tool>
  )
}

function derivePeerThreadState(
  peer: PeerThreadDescriptor,
  turnLive: boolean
): { state: ToolState; isRunning: boolean } {
  const terminal =
    peer.status === "completed" ||
    peer.status === "failed" ||
    peer.status === "max_turns" ||
    peer.status === "overflow" ||
    peer.status === "cancelled"
  const isRunning =
    turnLive && !terminal && (peer.isLive || peer.status !== null)
  if (isRunning) {
    return { state: "input-available", isRunning: true }
  }
  if (
    peer.status === "failed" ||
    peer.status === "max_turns" ||
    peer.status === "overflow"
  ) {
    return { state: "output-error", isRunning: false }
  }
  if (peer.status === "cancelled") {
    return { state: "output-interrupted", isRunning: false }
  }
  return { state: "output-available", isRunning: false }
}

/**
 * Collapsible thread card for a persistent in-tree peer agent.
 * Renders the peer's live and persisted transcript (including follow-up
 * agent-to-agent messages) and forwards inline approvals to the root handler.
 */
export function PeerThreadPart({
  peer,
  turnLive,
  onSubmitApprovals,
  defaultOpen,
}: {
  peer: PeerThreadDescriptor
  turnLive: boolean
  onSubmitApprovals?: (decisions: ApprovalDecision[]) => Promise<string[]>
  defaultOpen: boolean
}) {
  const { state, isRunning } = derivePeerThreadState(peer, turnLive)
  const title =
    peer.alias && peer.alias !== peer.peer
      ? `${peer.peer} (${peer.alias})`
      : peer.peer
  return (
    <Tool defaultOpen={defaultOpen || isRunning} data-testid="peer-thread-card">
      <ToolHeader
        title={title}
        state={state}
        icon={
          <MousePointerClickIcon className="size-4 text-muted-foreground" />
        }
      />
      <ToolContent>
        {peer.task ? (
          <p className="line-clamp-3 whitespace-pre-wrap text-xs text-muted-foreground">
            {peer.task}
          </p>
        ) : null}
        <SubagentTranscript
          sessionId={peer.sessionId}
          finished={!isRunning}
          isPeer
          keepLiveOverlay={turnLive}
          liveGeneration={peer.liveGeneration}
          onSubmitApprovals={onSubmitApprovals}
        />
      </ToolContent>
    </Tool>
  )
}

function SubagentTranscript({
  sessionId,
  finished,
  isPeer = false,
  keepLiveOverlay = false,
  liveGeneration,
  onSubmitApprovals,
}: {
  sessionId: string | null
  finished: boolean
  isPeer?: boolean
  keepLiveOverlay?: boolean
  liveGeneration?: number
  onSubmitApprovals?: (decisions: ApprovalDecision[]) => Promise<string[]>
}) {
  const {
    messages,
    isLive,
    isLoading,
    isError,
    isRecoveryPaused,
    retryRecovery,
  } = useSubagentTranscript({
    sessionId,
    finished,
    isPeer,
    keepLiveOverlay,
    liveGeneration,
  })
  // A cancelled child's own marker lists the tool calls the cancellation
  // aborted, so they render as interrupted rather than failed. Reuse the
  // shared empty set while streaming so memoized parts skip re-rendering.
  const interruptedToolCallIds = useMemo(
    () => collectInterruptedToolCallIds(messages),
    [messages]
  )
  const recoveryNotice = isRecoveryPaused ? (
    <div className="flex items-center gap-2 text-xs text-muted-foreground">
      <span>Transcript recovery paused.</span>
      <Button
        variant="link"
        size="sm"
        className="h-auto p-0 text-xs"
        onClick={retryRecovery}
        aria-label="Retry transcript loading"
      >
        Retry
      </Button>
    </div>
  ) : null

  if (messages.length === 0) {
    if (isRecoveryPaused) return recoveryNotice
    let placeholder = "Waiting for the agent to start..."
    if (isError) {
      placeholder = "Could not load transcript"
    } else if (isLoading) {
      placeholder = "Loading transcript..."
    } else if (finished) {
      placeholder = "No transcript available"
    }
    return <p className="text-xs text-muted-foreground">{placeholder}</p>
  }

  const status: ChatStatus | undefined =
    isLive && !finished ? "streaming" : undefined
  const lastMessageId = messages[messages.length - 1].id
  return (
    <div className="space-y-2">
      {messages.map((message) => (
        <div key={message.id}>
          <MessageParts
            message={message}
            status={status}
            isLastMessage={message.id === lastMessageId}
            interruptedToolCallIds={interruptedToolCallIds}
            onSubmitApprovals={onSubmitApprovals}
          />
        </div>
      ))}
      <AgentRunningLine status={status} messages={messages} />
      {recoveryNotice}
    </div>
  )
}

/** Tools that read best as a verb and their target, e.g. "Read app/page.tsx". */
const TARGETED_TOOLS: Record<string, { targetKey: string; verbs: ToolVerbs }> =
  {
    Skill: {
      targetKey: "skill",
      verbs: {
        running: "Loading skill",
        done: "Loaded skill",
        failed: "Failed to load skill",
      },
    },
    Read: {
      targetKey: "file_path",
      verbs: { running: "Reading", done: "Read", failed: "Failed to read" },
    },
    Write: {
      targetKey: "file_path",
      verbs: { running: "Writing", done: "Wrote", failed: "Failed to write" },
    },
    Edit: {
      targetKey: "file_path",
      verbs: { running: "Editing", done: "Edited", failed: "Failed to edit" },
    },
    Grep: {
      targetKey: "pattern",
      verbs: {
        running: "Searching for",
        done: "Searched for",
        failed: "Failed to search for",
      },
    },
    Glob: {
      targetKey: "pattern",
      verbs: { running: "Finding", done: "Found", failed: "Failed to find" },
    },
    [PEER_SPAWN_TOOL_NAME]: {
      targetKey: "name",
      verbs: {
        running: "Spawning peer",
        done: "Spawned peer",
        failed: "Failed to spawn peer",
      },
    },
    [PEER_SEND_TOOL_NAME]: {
      targetKey: "to",
      verbs: {
        running: "Messaging",
        done: "Messaged",
        failed: "Failed to message",
      },
    },
    [PEER_OUTPUT_TOOL_NAME]: {
      targetKey: "name",
      verbs: {
        running: "Reading output from",
        done: "Read output from",
        failed: "Failed to read output from",
      },
    },
    [PEER_LIST_TOOL_NAME]: {
      targetKey: "name",
      verbs: {
        running: "Listing peers",
        done: "Listed peers",
        failed: "Failed to list peers",
      },
    },
  }

/** Past this length the line truncates, so the command shows whole below. */
const COMMAND_TITLE_CHARS = 80

type ToolDisplay = {
  title: string
  icon: ReactNode
  verbs?: ToolVerbs
  /** Shell commands show the command as the title and only its output. */
  isCommand?: boolean
  /** A command the title cuts short, shown whole above its output. */
  fullCommand?: string
  /** A tool generated for a bound table or case; its raw name shows once opened. */
  isResourceTool?: boolean
}

/** How a tool line reads: commands, file and resource tools name what they act on. */
function getToolDisplay(
  toolName: string,
  input: unknown,
  resourceToolNames: ResourceToolNames
): ToolDisplay {
  const resourceTool = getResourceToolDisplay(
    toolName,
    input,
    resourceToolNames,
    TOOL_ICON_PROPS
  )
  if (resourceTool) {
    const { title, icon, verbs } = resourceTool
    return { title, icon, verbs, isResourceTool: true }
  }
  const record = asInputRecord(input)
  const command =
    toolName === "Bash" ? getNonEmptyString(record?.command) : null
  if (command) {
    const [firstLine, ...rest] = command.split("\n")
    const isCut = rest.length > 0 || firstLine.length > COMMAND_TITLE_CHARS
    return {
      title: rest.length > 0 ? `${firstLine} …` : firstLine,
      icon: <TerminalIcon />,
      isCommand: true,
      fullCommand: isCut ? command : undefined,
    }
  }
  const icon = getIcon(toolName, TOOL_ICON_PROPS)
  const targetedTool = Object.hasOwn(TARGETED_TOOLS, toolName)
    ? TARGETED_TOOLS[toolName]
    : undefined
  const target = targetedTool
    ? getNonEmptyString(record?.[targetedTool.targetKey])
    : null
  if (targetedTool) {
    // The target streams in with the input, so name the action meanwhile.
    return { title: target ?? "", icon, verbs: targetedTool.verbs }
  }
  return { title: getToolTitle(toolName, input), icon }
}

function getToolTitle(toolName: string, input: unknown): string {
  if (!AGENT_TOOL_NAMES.has(toolName)) {
    return toolName
  }

  const agentTarget = getAgentToolTarget(input)
  return agentTarget ? `${toolName}: ${agentTarget}` : toolName
}

function getAgentToolTarget(input: unknown, depth = 0): string | null {
  if (depth > 2) {
    return null
  }

  const inputRecord = asInputRecord(input)
  if (!inputRecord) {
    return null
  }

  for (const key of AGENT_TOOL_TARGET_KEYS) {
    const value = inputRecord[key]
    if (typeof value === "string" && value.trim()) {
      return value.trim()
    }
  }

  for (const key of AGENT_TOOL_NESTED_INPUT_KEYS) {
    const nestedTarget = getAgentToolTarget(inputRecord[key], depth + 1)
    if (nestedTarget) {
      return nestedTarget
    }
  }

  return null
}

function asInputRecord(input: unknown): Record<string, unknown> | null {
  if (typeof input === "string") {
    const trimmed = input.trim()
    if (!trimmed) {
      return null
    }
    try {
      const parsed: unknown = JSON.parse(trimmed)
      return asInputRecord(parsed)
    } catch {
      return null
    }
  }

  if (!input || typeof input !== "object" || Array.isArray(input)) {
    return null
  }

  return input as Record<string, unknown>
}

export const MemoizedMessagePart = memo(MessagePart, (prev, next) => {
  if (
    prev.partIdx !== next.partIdx ||
    prev.id !== next.id ||
    prev.role !== next.role ||
    prev.status !== next.status ||
    prev.isLastMessage !== next.isLastMessage ||
    prev.turnCancelled !== next.turnCancelled ||
    prev.interruptedToolCallIds !== next.interruptedToolCallIds ||
    prev.onSubmitApprovals !== next.onSubmitApprovals ||
    prev.reasoningSeconds !== next.reasoningSeconds ||
    !sameActor(prev.author, next.author) ||
    prev.own !== next.own
  ) {
    return false
  }

  const prevPart = prev.part
  const nextPart = next.part

  if (prevPart.type !== nextPart.type) {
    return false
  }

  if (prevPart.type === "text" || prevPart.type === "reasoning") {
    // A reasoning part's state ends its thinking line.
    const sameState = prevPart.state === (nextPart as typeof prevPart).state
    return prevPart.text === (nextPart as typeof prevPart).text && sameState
  }

  if (isToolUIPart(prevPart) && isToolUIPart(nextPart)) {
    return (
      prevPart.toolCallId === nextPart.toolCallId &&
      prevPart.state === nextPart.state &&
      prevPart.input === nextPart.input &&
      prevPart.output === nextPart.output &&
      getToolDenial(prevPart)?.reason === getToolDenial(nextPart)?.reason &&
      ("errorText" in prevPart
        ? (prevPart as { errorText?: string }).errorText
        : undefined) ===
        ("errorText" in nextPart
          ? (nextPart as { errorText?: string }).errorText
          : undefined)
    )
  }

  return prevPart === nextPart
})
MemoizedMessagePart.displayName = "MessagePart"

/** A message that joined the turn names its own sender, as a prompt does. */
function partSender(
  part: UIMessage["parts"][number],
  message: Pick<UIMessage, "role" | "metadata">
): unknown {
  if (part.type === USER_MESSAGE_DATA_PART_TYPE) return part.data
  if (message.role === "user") return message.metadata
  return null
}

/** A message's recorded author, labelled as a Tracecat member. */
function webActor(metadata: unknown): MessageActor | null {
  const name = getMessageAuthorName(metadata)
  return name ? { name, fromSlack: false, linked: true } : null
}

function sameActor(
  a: MessageActor | null | undefined,
  b: MessageActor | null | undefined
): boolean {
  return (
    a?.name === b?.name &&
    a?.fromSlack === b?.fromSlack &&
    a?.linked === b?.linked
  )
}
