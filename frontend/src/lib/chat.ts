import * as ai from "ai"
import type {
  AgentSessionEntity,
  AgentSessionRead,
  AgentSessionReadVercel,
  ApprovalRead,
  ApprovalStatus,
  ChannelMessage,
  ChatReadMinimal,
  ChatReadVercel,
  MessageAuthor,
  UIMessage,
} from "@/client"
import { getDisplayName } from "@/lib/auth"
import { invalidateCaseCommentQueries } from "@/lib/cases/comment-queries"
import { invalidateCaseActivityQueries } from "@/lib/cases/invalidation"
import type { QueryClient } from "@/lib/query"

/** How the backend names a generated resource tool for display. */
export type ResourceToolLabel = {
  kind: string
  operation: string
  display_name: string
}

export type ApprovalCard = {
  tool_call_id: string
  tool_name: string
  args?: unknown
  status?: ApprovalStatus
  decision?: ApprovalRead["decision"]
  reason?: string | null
  /** Set on reloaded approvals for tools generated from a bound resource. */
  resource?: ResourceToolLabel
}

type PersistedApprovalDecision = NonNullable<ApprovalRead["decision"]>
type ToolApprovedDecision = Extract<
  PersistedApprovalDecision,
  { kind: "tool-approved" }
>
type ToolDeniedDecision = Extract<
  PersistedApprovalDecision,
  { kind: "tool-denied" }
>

type ServerToolPart = Extract<UIMessage["parts"][number], { state: string }>
type LegacyToolState =
  | "approval-requested"
  | "approval-responded"
  | "output-denied"
type ToolState = ai.ToolUIPart["state"] | LegacyToolState

/**
 * UI data part identifier for turn-cancelled markers. Streamed live at the
 * point of interruption and persisted server-side so reloads keep the marker.
 */
export const CANCELLED_DATA_PART_TYPE = "data-cancelled"

/**
 * Payload of a {@link CANCELLED_DATA_PART_TYPE} part. `tool_call_ids` is the
 * structured interrupt signal: the backend loopback records which tool calls
 * the interrupt aborted mid-flight (by cancel-then-error ordering, not error
 * text) and carries them on both the live stream event and the persisted
 * marker row.
 */
export type CancelledPartData = {
  reason?: string | null
  tool_call_ids?: string[] | null
}

/**
 * Extract the interrupted tool call IDs from a cancelled data part's payload.
 * Returns an empty array for legacy payloads that predate the field.
 */
export function getCancelledPartToolCallIds(data: unknown): string[] {
  if (!data || typeof data !== "object") {
    return []
  }
  const toolCallIds = (data as CancelledPartData).tool_call_ids
  if (!Array.isArray(toolCallIds)) {
    return []
  }
  return toolCallIds.filter((id): id is string => typeof id === "string")
}

const NO_INTERRUPTED_TOOL_CALL_IDS: ReadonlySet<string> = new Set()

/**
 * Tool call IDs that the cancelled markers in these messages say an interrupt
 * aborted. Shares one empty set so memoized parts skip re-rendering.
 */
export function collectInterruptedToolCallIds(
  messages: readonly Pick<ai.UIMessage, "parts">[]
): ReadonlySet<string> {
  const toolCallIds = new Set<string>()
  for (const { parts } of messages) {
    for (const part of parts) {
      if (part.type === CANCELLED_DATA_PART_TYPE) {
        for (const toolCallId of getCancelledPartToolCallIds(part.data)) {
          toolCallIds.add(toolCallId)
        }
      }
    }
  }
  return toolCallIds.size > 0 ? toolCallIds : NO_INTERRUPTED_TOOL_CALL_IDS
}

/**
 * Whether a part counts as assistant content when attributing a cancelled
 * marker to the message the user stopped. Structural parts (step-start) and
 * data-* markers can share a message with the live-streamed cancelled marker,
 * and must not stop the marker from tagging the preceding content message
 * that holds the interrupted tool calls.
 */
function isCancelAttributionContentPart(
  part: ai.UIMessage["parts"][number]
): boolean {
  if (part.type === "step-start" || part.type.startsWith("data-")) {
    return false
  }
  if (part.type === "text" || part.type === "reasoning") {
    return typeof part.text === "string" && part.text.trim().length > 0
  }
  return true
}

/**
 * Messages whose turn the user stopped, plus the tool calls those interrupts
 * aborted. The live stream appends the cancelled marker to the assistant
 * message itself, while reloaded history keeps it as a standalone message
 * after the content, so both tag the stopped content message.
 */
export function collectCancelledTurns(
  messages: readonly Pick<ai.UIMessage, "id" | "parts">[]
): {
  cancelledTurnMessageIds: ReadonlySet<string>
  interruptedToolCallIds: ReadonlySet<string>
} {
  const ids = new Set<string>()
  let lastContentMessageId: string | null = null
  for (const message of messages) {
    let hasCancelledPart = false
    let hasContentParts = false
    for (const part of message.parts ?? []) {
      if (part.type === CANCELLED_DATA_PART_TYPE) {
        hasCancelledPart = true
      } else if (isCancelAttributionContentPart(part)) {
        hasContentParts = true
      }
    }
    if (hasCancelledPart) {
      ids.add(message.id)
      if (!hasContentParts && lastContentMessageId) {
        ids.add(lastContentMessageId)
      }
    }
    if (hasContentParts) {
      lastContentMessageId = message.id
    }
  }
  return {
    cancelledTurnMessageIds: ids,
    interruptedToolCallIds: collectInterruptedToolCallIds(messages),
  }
}

/**
 * Error strings the Claude SDK records for tool calls that were aborted by a
 * user interrupt rather than failing on their own.
 *
 * LEGACY FALLBACK ONLY: new cancelled turns carry structured interrupt
 * metadata (`tool_call_ids` on the data-cancelled part, see
 * {@link getCancelledPartToolCallIds}) and the UI prefers that signal. This
 * substring check remains solely for histories persisted before the
 * structured metadata existed, whose markers lack `tool_call_ids`. Do not add
 * new patterns; extend the structured signal instead.
 */
const INTERRUPT_ARTIFACT_ERROR_PATTERNS = [
  "MCP error -32001",
  "The operation was aborted",
  "Request was aborted",
  "[Request interrupted by user",
  // The SDK's tool-denial phrasing: recorded when a pending approval is
  // resolved by the interrupt. New turns report these via `tool_call_ids`.
  "doesn't want to take this action",
]

/**
 * Whether a tool error text is an artifact of the user stopping the turn
 * (SDK/MCP abort plumbing) rather than a genuine tool failure. Only
 * meaningful for messages in a cancelled turn, and only consulted when the
 * turn's cancelled marker carries no structured `tool_call_ids` (legacy
 * histories).
 */
export function isInterruptArtifactError(errorText: string): boolean {
  return INTERRUPT_ARTIFACT_ERROR_PATTERNS.some((pattern) =>
    errorText.includes(pattern)
  )
}

export function isAgentSessionEntity(
  value: unknown
): value is AgentSessionEntity {
  return (
    value === "case" ||
    value === "agent_preset" ||
    value === "agent_preset_builder" ||
    value === "copilot" ||
    value === "workflow" ||
    value === "approval" ||
    value === "external_channel"
  )
}

/**
 * Either arm of a session/chat union, in list (`*Read`) or Vercel
 * (`*ReadVercel`) shape. Only the AgentSession arms carry `last_error`; the
 * legacy Chat arms do not, which is what lets `getSessionLastError` narrow.
 */
export type SessionOrChat =
  | AgentSessionRead
  | AgentSessionReadVercel
  | ChatReadMinimal
  | ChatReadVercel

/**
 * Read the persisted terminal error of a session's most recent run.
 *
 * Present iff the last run errored (errors are run-ending and clear on the next
 * turn). Lives only on the AgentSession arms of the union — legacy Chat rows
 * have no such field — so this returns null for those arms.
 */
export function getSessionLastError(session: SessionOrChat): string | null {
  return "last_error" in session ? (session.last_error ?? null) : null
}

/**
 * Type guard to check if a part is a data part.
 * DataUIPart has a `data` property and type starting with "data-"
 */
function isDataPart(
  part: UIMessage["parts"][number]
): part is Extract<UIMessage["parts"][number], { data: unknown }> {
  return "data" in part
}

/**
 * Type guard to check if a part is a tool part (has state property).
 */
function isToolPart(
  part: UIMessage["parts"][number]
): part is Extract<UIMessage["parts"][number], { state: string }> {
  return (
    "state" in part &&
    typeof (part as { state?: string }).state === "string" &&
    ((part as { state: string }).state === "input-streaming" ||
      (part as { state: string }).state === "input-available" ||
      (part as { state: string }).state === "output-available" ||
      (part as { state: string }).state === "output-error")
  )
}

/**
 * Type guard for basic UI parts (text, reasoning, file, etc.).
 */
function isBasicUIPart(
  part: UIMessage["parts"][number]
): part is Extract<
  UIMessage["parts"][number],
  | { type: "text" }
  | { type: "reasoning" }
  | { type: "file" }
  | { type: "step-start" }
  | { type: "source-url" }
  | { type: "source-document" }
> {
  return (
    part.type === "text" ||
    part.type === "reasoning" ||
    part.type === "file" ||
    part.type === "step-start" ||
    part.type === "source-url" ||
    part.type === "source-document"
  )
}

const TOOL_INPUT_DELTA_FLUSH_MS = 100

type ToolInputDeltaChunk = Extract<
  ai.UIMessageChunk,
  { type: "tool-input-delta" }
>

/**
 * Merges consecutive `tool-input-delta` chunks for the same tool call.
 *
 * The AI SDK re-parses a tool call's whole accumulated input on every delta
 * and publishes a message update for each one, so a large input streamed in
 * small fragments (or replayed in one burst on reconnect) costs quadratic
 * parsing plus one render per fragment. Pending text is flushed before any
 * other chunk, so chunk order is preserved.
 */
export function coalesceToolInputDeltas(
  flushMs = TOOL_INPUT_DELTA_FLUSH_MS
): TransformStream<ai.UIMessageChunk, ai.UIMessageChunk> {
  let pending: ToolInputDeltaChunk | null = null
  let timer: ReturnType<typeof setTimeout> | null = null

  const flush = (
    controller: TransformStreamDefaultController<ai.UIMessageChunk>
  ) => {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    if (pending) {
      const chunk = pending
      pending = null
      controller.enqueue(chunk)
    }
  }

  return new TransformStream<ai.UIMessageChunk, ai.UIMessageChunk>({
    transform(chunk, controller) {
      if (chunk.type !== "tool-input-delta") {
        flush(controller)
        controller.enqueue(chunk)
        return
      }
      if (pending?.toolCallId === chunk.toolCallId) {
        pending = {
          ...pending,
          inputTextDelta: pending.inputTextDelta + chunk.inputTextDelta,
        }
        return
      }
      flush(controller)
      pending = { ...chunk }
      timer = setTimeout(() => {
        try {
          flush(controller)
        } catch {
          // The stream was cancelled or errored; there is nobody to deliver to.
        }
      }, flushMs)
    },
    flush(controller) {
      flush(controller)
    },
  })
}

/**
 * Re-render throttle for live chat transcripts. Without it every stream chunk
 * re-renders the whole transcript, which freezes the page on long turns.
 */
export const CHAT_MESSAGES_THROTTLE_MS = 50

type CoalescingChatTransportOptions = NonNullable<
  ConstructorParameters<typeof ai.DefaultChatTransport<ai.UIMessage>>[0]
> & {
  /** Called when a reconnect streams more than an empty start and finish. */
  onReconnectContent?: () => void
}

/** Default transport that merges streamed tool input fragments. */
export class CoalescingChatTransport extends ai.DefaultChatTransport<ai.UIMessage> {
  private readonly onReconnectContent?: () => void

  constructor({
    onReconnectContent,
    ...options
  }: CoalescingChatTransportOptions = {}) {
    super(options)
    this.onReconnectContent = onReconnectContent
  }

  protected override processResponseStream(stream: ReadableStream<Uint8Array>) {
    return super
      .processResponseStream(stream)
      .pipeThrough(coalesceToolInputDeltas())
  }

  override async reconnectToStream(
    options: Parameters<
      ai.DefaultChatTransport<ai.UIMessage>["reconnectToStream"]
    >[0]
  ) {
    const stream = await super.reconnectToStream(options)
    const onContent = this.onReconnectContent
    if (stream === null || !onContent) return stream
    // A turn that already ended reconnects as a bare start and finish.
    return stream.pipeThrough(
      new TransformStream<ai.UIMessageChunk, ai.UIMessageChunk>({
        transform(chunk, controller) {
          if (chunk.type !== "start" && chunk.type !== "finish") onContent()
          controller.enqueue(chunk)
        },
      })
    )
  }
}

export function toUIMessage(message: UIMessage): ai.UIMessage {
  return {
    id: message.id,
    role: message.role,
    ...(message.metadata != null ? { metadata: message.metadata } : {}),
    parts: message.parts.map(
      (part): ai.UIMessagePart<ai.UIDataTypes, ai.UITools> => {
        // Type-narrowing with guards ensures proper typing
        if (isDataPart(part)) {
          return part as ai.DataUIPart<ai.UIDataTypes>
        }

        if (isToolPart(part)) {
          return part as ai.ToolUIPart
        }

        if (isBasicUIPart(part)) {
          // Cast needed due to nominal type differences (e.g., providerMetadata)
          // but types are structurally compatible
          return part as ai.UIMessagePart<ai.UIDataTypes, ai.UITools>
        }

        // Exhaustiveness check: TypeScript will error if new part types are added
        const _exhaustive: never = part
        throw new Error(
          `Unhandled UI message part type: ${JSON.stringify(part)}`
        )
      }
    ),
  }
}

function normalizeToolPartForServer(
  part: ai.ToolUIPart | ai.DynamicToolUIPart
): ServerToolPart {
  const state = part.state as ToolState

  switch (state) {
    case "input-streaming":
    case "input-available":
    case "output-available":
    case "output-error":
      return part as unknown as ServerToolPart
    case "approval-requested":
    case "approval-responded": {
      const { approval: _approval, ...rest } = part as ai.DynamicToolUIPart & {
        approval?: unknown
      }
      return { ...rest, state: "input-available" } as unknown as ServerToolPart
    }
    case "output-denied": {
      const { approval, ...rest } = part as ai.DynamicToolUIPart & {
        approval?: { reason?: string | null }
      }
      return {
        ...rest,
        state: "output-error",
        errorText:
          approval?.reason?.trim() ||
          "Tool execution was denied by user approval.",
      } as unknown as ServerToolPart
    }
    default: {
      const _exhaustive: never = state
      throw new Error(
        `Unhandled tool part state in server conversion: ${JSON.stringify(_exhaustive)}`
      )
    }
  }
}

export function toServerUIMessage(message: ai.UIMessage): UIMessage {
  const parts = message.parts.map((part): UIMessage["parts"][number] => {
    if (ai.isToolUIPart(part)) {
      return normalizeToolPartForServer(part)
    }
    return part as UIMessage["parts"][number]
  })

  return {
    id: message.id,
    role: message.role,
    metadata: message.metadata,
    parts,
  }
}

const UPDATE_ON_ACTIONS: Partial<Record<AgentSessionEntity, Array<string>>> = {
  case: ["core.cases.update_case", "core.cases.create_comment"],
  agent_preset_builder: ["internal.builder.update_preset"],
}

// mapping from chatentity to
/**
 * Maps chat entity types to their query invalidation logic.
 * Each entity type defines how to invalidate related queries when updates occur.
 */
export const ENTITY_TO_INVALIDATION: Record<
  AgentSessionEntity,
  {
    predicate: (toolName: string) => boolean
    handler: (
      queryClient: QueryClient,
      workspaceId: string,
      entityId: string
    ) => void
  }
> = {
  case: {
    predicate: (toolName: string) =>
      Boolean(UPDATE_ON_ACTIONS.case?.includes(toolName)),
    handler: (queryClient, workspaceId, entityId) => {
      // Invalidate cases list for workspace
      queryClient.invalidateQueries({ queryKey: ["cases", workspaceId] })
      invalidateCaseActivityQueries(queryClient, entityId, workspaceId)
      invalidateCaseCommentQueries(queryClient, entityId, workspaceId)
    },
  },
  agent_preset: {
    predicate: () => false,
    handler: (_queryClient, _workspaceId, _entityId) => {
      // No invalidation logic for agent presets yet; placeholder for future support.
    },
  },
  agent_preset_builder: {
    predicate: (toolName: string) =>
      Boolean(UPDATE_ON_ACTIONS.agent_preset_builder?.includes(toolName)),
    handler: (queryClient, workspaceId, entityId) => {
      // Invalidate agent preset detail and workspace list
      queryClient.invalidateQueries({
        queryKey: ["agent-presets", workspaceId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset", workspaceId, entityId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset-versions", workspaceId, entityId],
      })
    },
  },
  copilot: {
    predicate: () => false,
    handler: (_queryClient, _workspaceId, _entityId) => {
      // No invalidation logic for copilot
    },
  },
  workflow: {
    predicate: () => false,
    handler: (_queryClient, _workspaceId, _entityId) => {
      // No invalidation logic for workflow entity
    },
  },
  approval: {
    predicate: () => false,
    handler: (_queryClient, _workspaceId, _entityId) => {
      // No invalidation logic for approval entity
    },
  },
  external_channel: {
    predicate: () => false,
    handler: (_queryClient, _workspaceId, _entityId) => {
      // No invalidation logic for external channel entity
    },
  },
}

export type ModelInfo = {
  name: string
  provider: string
  baseUrl?: string | null
  iconId?: string
}

/**
 * UI data part identifier for a user message that joined the running turn,
 * such as a steering message. Reloaded history shows it as a user message.
 */
export const USER_MESSAGE_DATA_PART_TYPE = "data-user-message"

/** Payload of a {@link USER_MESSAGE_DATA_PART_TYPE} part. */
export type UserMessageData = {
  /** The ID the client sent the message under, if it had one. */
  id: string | null
  text: string
  /** The forwards and earlier thread a channel message carried. */
  channelMessage: ChannelMessageData | null
}

/** A `data-user-message` payload, or null if malformed. */
export function getUserMessageData(data: unknown): UserMessageData | null {
  if (!data || typeof data !== "object") return null
  const text = "text" in data ? data.text : undefined
  const id = "id" in data ? data.id : undefined
  if (typeof text !== "string") return null
  return {
    id: typeof id === "string" ? id : null,
    text,
    channelMessage:
      "channel_message" in data
        ? getChannelMessageData(data.channel_message)
        : null,
  }
}

/** UI data part identifier for a user message that is a channel message. */
export const CHANNEL_MESSAGE_DATA_PART_TYPE = "data-channel-message"

/** Payload of a {@link CHANNEL_MESSAGE_DATA_PART_TYPE} part. */
export type ChannelMessageData = ChannelMessage

/** A channel message payload, or null if malformed. */
export function getChannelMessageData(
  data: unknown
): ChannelMessageData | null {
  if (!data || typeof data !== "object") return null
  if (!("text" in data) || typeof data.text !== "string") return null
  if (!("quoted" in data) || !Array.isArray(data.quoted)) return null
  if (!("sender" in data) || !data.sender || typeof data.sender !== "object") {
    return null
  }
  return data as ChannelMessageData
}

/** The id of a recorded message author, or null if none was recorded. */
export function getAuthorId(author: unknown): string | null {
  if (!author || typeof author !== "object") return null
  return "id" in author && typeof author.id === "string" ? author.id : null
}

/** Who sent a user message, as the chat labels them. */
export type MessageActor = {
  name: string
  /** Sent from Slack rather than typed in Tracecat. */
  fromSlack: boolean
  /** The name is a Tracecat member's: a web author or a linked Slack sender. */
  linked: boolean
}

/** The Tracecat user ID of a user message's author, or null if none was recorded. */
export function getMessageAuthorId(metadata: unknown): string | null {
  if (!metadata || typeof metadata !== "object") return null
  const author = "author" in metadata ? metadata.author : undefined
  if (!author || typeof author !== "object") return null
  return "id" in author && typeof author.id === "string" ? author.id : null
}

/** The display name of a user message's author, or null if none was recorded. */
export function getMessageAuthorName(metadata: unknown): string | null {
  if (!metadata || typeof metadata !== "object") return null
  const author = "author" in metadata ? metadata.author : undefined
  if (!author || typeof author !== "object") return null
  if (!("email" in author) || typeof author.email !== "string") return null
  return getDisplayName(author as MessageAuthor)
}

/**
 * Payload of a `data-compaction` part: the compaction phase and the token
 * count of the conversation before it was compacted.
 */
export type CompactionData = {
  phase?: "started" | "completed" | "failed"
  pre_tokens?: number
}

/** A `data-compaction` payload, or an empty one if malformed. */
export function getCompactionData(data: unknown): CompactionData {
  return data && typeof data === "object" ? (data as CompactionData) : {}
}

/**
 * Per-toolCallId lifecycle bookkeeping accumulated in the population pass of
 * {@link transformMessages}. Positions are `"msgIndex-partIndex"` string keys.
 */
type ToolCallTrace = {
  /** Position of the dedupe winner, and whether it carries output. */
  keptPos?: string
  hasOutput: boolean
  /** Position of the input-available part that opened the call. */
  openPos?: string
  /** Position of the approval-request part matched to this call. */
  approvalPos?: string
  /** Position of the output-* part that closed the call. */
  closePos?: string
  /** Position of the most recent approval-request part naming this call. */
  lastApprovalPos?: string
  /** Whether this chat already sent a decision for the call. */
  isDecided?: boolean
}

/** Validate the custom approval data-part payload at the generated `unknown` boundary. */
export function isApprovalCardArray(data: unknown): data is ApprovalCard[] {
  return (
    Array.isArray(data) &&
    data.every((item: unknown) => {
      if (!item || typeof item !== "object") {
        return false
      }
      return (
        "tool_call_id" in item &&
        typeof item.tool_call_id === "string" &&
        item.tool_call_id.length > 0 &&
        "tool_name" in item &&
        typeof item.tool_name === "string" &&
        item.tool_name.length > 0
      )
    })
  )
}

/** Whether a persisted approval decision contains tool argument overrides. */
export function isToolApprovedDecision(
  decision: unknown
): decision is ToolApprovedDecision {
  return (
    typeof decision === "object" &&
    decision !== null &&
    "kind" in decision &&
    decision.kind === "tool-approved"
  )
}

/** Whether a persisted approval decision denies a tool call. */
export function isToolDeniedDecision(
  decision: unknown
): decision is ToolDeniedDecision {
  return (
    typeof decision === "object" &&
    decision !== null &&
    "kind" in decision &&
    decision.kind === "tool-denied"
  )
}

/** A tool call the user denied when asked to approve it. */
export type ToolDenial = {
  /** The user's reason, when one was recorded. */
  reason: string | null
}

type AnyToolPart = ai.ToolUIPart | ai.DynamicToolUIPart

type ToolResultPart = Extract<
  AnyToolPart,
  { state: "output-available" | "output-error" }
>

function isToolResultPart(part: AnyToolPart): part is ToolResultPart {
  return part.state === "output-available" || part.state === "output-error"
}

/**
 * The denial recorded on a tool call's result, or null. Tracecat tags a denied
 * call's result with `callProviderMetadata.tracecat.approval = "rejected"`,
 * since the result itself is error text written for the model.
 */
export function getToolDenial(part: AnyToolPart): ToolDenial | null {
  if (!isToolResultPart(part)) {
    return null
  }
  const tracecat = part.callProviderMetadata?.tracecat
  if (!tracecat || tracecat.approval !== "rejected") {
    return null
  }
  const reason =
    typeof tracecat.reason === "string" ? tracecat.reason.trim() : ""
  return { reason: reason || null }
}

/** The decisions an approval submission sent, as loose records. */
function getSubmittedDecisions(
  part: ai.UIMessage["parts"][number]
): Record<string, unknown>[] {
  if (part.type !== "data-continue") {
    return []
  }
  const decisions = (part as { data?: { decisions?: unknown } }).data?.decisions
  return Array.isArray(decisions)
    ? decisions.filter(
        (decision): decision is Record<string, unknown> =>
          Boolean(decision) && typeof decision === "object"
      )
    : []
}

/**
 * Tag the results of calls this chat denied, as reloaded history does.
 *
 * A live continuation streams the denied call's result as an error before the
 * session's saved history, which carries the tag, replaces it. The user's
 * decision is in the approval submission, so it tags the result meanwhile.
 */
export function markLiveDenials(
  messages: ai.UIMessage[],
  sentDecisions: readonly Record<string, unknown>[] = []
): ai.UIMessage[] {
  const reasons = new Map<string, string>()
  const overrides = new Map<string, unknown>()
  // A submission stays in the transcript only until the saved history
  // replaces it, so decisions this tab sent are passed in as well.
  const decisions = [
    ...sentDecisions,
    ...messages.flatMap((message) =>
      message.parts.flatMap((part) => getSubmittedDecisions(part))
    ),
  ]
  for (const decision of decisions) {
    const { action, tool_call_id, reason, override_args } = decision
    if (typeof tool_call_id !== "string") continue
    if (action === "deny") {
      reasons.set(tool_call_id, typeof reason === "string" ? reason : "")
    } else if (action === "override" && override_args) {
      overrides.set(tool_call_id, override_args)
    }
  }
  if (reasons.size === 0 && overrides.size === 0) {
    return messages
  }
  const resultIds = new Set(
    messages.flatMap((message) =>
      message.parts.flatMap((part) =>
        ai.isToolUIPart(part) && isToolResultPart(part) ? [part.toolCallId] : []
      )
    )
  )
  return messages.map((message) => {
    let tagged = false
    const parts = message.parts.map((part) => {
      // Show the arguments the call ran with, not the ones it asked for.
      if (ai.isToolUIPart(part) && overrides.has(part.toolCallId)) {
        tagged = true
        return { ...part, input: overrides.get(part.toolCallId) } as typeof part
      }
      if (
        !ai.isToolUIPart(part) ||
        !reasons.has(part.toolCallId) ||
        getToolDenial(part) ||
        (!isToolResultPart(part) && resultIds.has(part.toolCallId))
      ) {
        return part
      }
      tagged = true
      // The continuation replays a denied call before its result arrives,
      // so show the decision instead of a running call meanwhile.
      const result = isToolResultPart(part)
        ? part
        : ({
            ...part,
            state: "output-error",
            errorText: "Tool execution was denied by user approval.",
          } as unknown as typeof part)
      return {
        ...result,
        callProviderMetadata: {
          ...part.callProviderMetadata,
          tracecat: {
            approval: "rejected",
            reason: reasons.get(part.toolCallId) ?? "",
          },
        },
      }
    })
    return tagged ? { ...message, parts } : message
  })
}

/** Tool call IDs whose approval card still waits for a decision. */
export function getPendingApprovalIds(messages: ai.UIMessage[]): Set<string> {
  const toolCallIds = new Set<string>()
  // Cards whose calls already have a result no longer wait.
  for (const message of transformMessages(messages)) {
    for (const part of message.parts) {
      if (
        part.type !== "data-approval-request" ||
        !isApprovalCardArray(part.data)
      ) {
        continue
      }
      for (const approval of part.data) {
        if ((approval.status ?? "pending") === "pending") {
          toolCallIds.add(approval.tool_call_id)
        }
      }
    }
  }
  return toolCallIds
}

/**
 * Concatenates all text parts from a message into a single string.
 * Skips non-text parts and preserves paragraph breaks between multiple parts.
 */
export function getAssistantText(parts: UIMessage["parts"]): string {
  if (!parts || parts.length === 0) {
    return ""
  }

  return parts.reduce<string>((accumulator, part) => {
    // Ignore non-text parts to avoid copying tool input/output.
    if (part.type !== "text") {
      return accumulator
    }

    const partText =
      "text" in part && typeof part.text === "string" ? part.text : ""

    if (partText.length === 0) {
      return accumulator
    }

    return accumulator.length > 0 ? `${accumulator}\n\n${partText}` : partText
  }, "")
}
/**
 * Whether a message is a prompt that starts a turn. An approval submission is
 * a user message too, but it continues the turn it answers.
 */
export function isUserPrompt(
  message: Pick<ai.UIMessage, "role" | "parts">
): boolean {
  return (
    message.role === "user" &&
    message.parts.some(
      (part) =>
        part.type === "text" || part.type === CHANNEL_MESSAGE_DATA_PART_TYPE
    )
  )
}

/**
 * vercel.py streams StreamError.format() as reply text and as errorText. The
 * chat shows it as an error line, so drop the reply copy.
 */
export function withoutStreamedError(
  messages: ai.UIMessage[],
  error: string | null
): ai.UIMessage[] {
  const last = messages.at(-1)
  if (!error || last?.role !== "assistant") return messages
  const parts = last.parts.filter(
    (part) => !(part.type === "text" && part.text.trim() === error)
  )
  if (parts.length === last.parts.length) return messages
  const rest = messages.slice(0, -1)
  return parts.length > 0 ? [...rest, { ...last, parts }] : rest
}

/**
 * Transforms UI messages by managing tool call state visibility.
 *
 * Implements a state machine that tracks tool call lifecycle:
 * - input-available: Tool call initiated
 * - approval-request: Awaiting user approval
 * - output-available/output-error: Tool call completed
 *
 * Visibility rules:
 * - Streaming tool inputs remain visible
 * - Completed tool calls collapse their input and approval parts
 * - Pending approvals (without output) remain visible, and draw their call
 * - Duplicate DB/stream seam copies render once: latest output wins, otherwise
 *   the latest occurrence wins
 * - A call renders in the card that opened it, even when its output arrives in
 *   a later message, such as an approval continuation or after the turn's
 *   cancelled marker
 *
 * @param messages - Array of UI messages to transform
 * @returns Transformed messages with appropriate parts hidden/visible
 */
export function transformMessages(messages: ai.UIMessage[]): ai.UIMessage[] {
  // One lifecycle record per toolCallId; positions are "msgIndex-partIndex".
  const traces = new Map<string, ToolCallTrace>()
  // Array positions to ignore (using "msgIndex-partIndex" string format)
  const ignorePos = new Set<string>()
  let pendingCompactionStartPos: string | null = null

  const getTrace = (toolCallId: string): ToolCallTrace => {
    let trace = traces.get(toolCallId)
    if (!trace) {
      trace = { hasOutput: false }
      traces.set(toolCallId, trace)
    }
    return trace
  }

  // Dedupe DB/stream seam copies: an output-bearing copy supersedes any kept
  // copy; a non-output copy is ignored when an output copy is kept; otherwise
  // the latest occurrence wins. Ignored positions accumulate in `ignorePos`.
  const recordDedupe = (
    trace: ToolCallTrace,
    posKey: string,
    hasOutput: boolean
  ) => {
    if (hasOutput) {
      if (trace.keptPos) ignorePos.add(trace.keptPos)
      trace.keptPos = posKey
      trace.hasOutput = true
    } else if (trace.hasOutput) {
      ignorePos.add(posKey)
    } else {
      if (trace.keptPos) ignorePos.add(trace.keptPos)
      trace.keptPos = posKey
      trace.hasOutput = false
    }
  }

  for (const [i, message] of messages.entries()) {
    for (const [j, part] of message.parts.entries()) {
      const posKey = `${i}-${j}`

      if (ai.isToolUIPart(part)) {
        const { state, toolCallId } = part
        const hasOutput =
          state === "output-available" || state === "output-error"
        const trace = getTrace(toolCallId)
        recordDedupe(trace, posKey, hasOutput)

        if (
          !trace.hasOutput &&
          (state === "input-streaming" || state === "input-available")
        ) {
          // OPEN STATE
          // If we encounter an input part, we open a tool call state.
          // A fresh open supersedes any prior open/approval bookkeeping.
          trace.openPos = posKey
          trace.approvalPos = undefined
          trace.closePos = undefined
        } else if (hasOutput) {
          // CLOSE STATE
          // If we encounter an output-* part:
          // 1. Close the tool call state by hiding the input-* + approval parts
          // 2. Merge the input args into the output part
          if (trace.openPos) {
            ignorePos.add(trace.openPos) // Hide open state
          }
          if (trace.approvalPos) {
            ignorePos.add(trace.approvalPos) // Hide approval state
          }
          trace.closePos = posKey
        }
      } else if (part.type === "data-approval-request") {
        // Handle approval request parts
        // 1. If approval request we mark positions, only ignore if we hit a close state
        // 2. If we see approval requests after a close state, we should ignore the approval requests
        const approvals = isApprovalCardArray(part.data) ? part.data : []
        for (const approval of approvals) {
          const toolCallId = approval.tool_call_id
          const trace = getTrace(toolCallId)
          trace.lastApprovalPos = posKey
          // For each approval find the matching open state and update the approval state
          if (trace.openPos || trace.approvalPos || trace.closePos) {
            // If we already have a close state, ignore this approval request
            if (trace.closePos) {
              ignorePos.add(posKey)
            }
            trace.approvalPos = posKey
          }
        }
      } else if (part.type === "data-continue") {
        for (const { tool_call_id: toolCallId } of getSubmittedDecisions(
          part
        )) {
          if (typeof toolCallId === "string") {
            getTrace(toolCallId).isDecided = true
          }
        }
      } else if (part.type === "data-compaction") {
        const { phase } = getCompactionData(part.data)

        if (phase === "started") {
          if (pendingCompactionStartPos) {
            ignorePos.add(pendingCompactionStartPos)
          }
          pendingCompactionStartPos = posKey
        } else if (phase === "completed" || phase === "failed") {
          if (pendingCompactionStartPos) {
            ignorePos.add(pendingCompactionStartPos)
            pendingCompactionStartPos = null
          }
        }
      }
    }
  }

  // Open positions whose call closed later, mapped to the closing output.
  const closedAt = new Map<string, string>()
  for (const { openPos, closePos } of traces.values()) {
    if (openPos && closePos) {
      closedAt.set(openPos, closePos)
    }
  }

  // Calls still waiting on a card; the card draws them until they are decided.
  const awaitingCard = new Set<string>()
  for (const [toolCallId, trace] of traces) {
    if (
      !trace.hasOutput &&
      !trace.isDecided &&
      trace.lastApprovalPos &&
      !ignorePos.has(trace.lastApprovalPos)
    ) {
      awaitingCard.add(toolCallId)
    }
  }

  // Finally walk through each message and filter out the ignored positions
  const finalMessages: ai.UIMessage[] = []
  for (const [i, message] of messages.entries()) {
    const newParts: ai.UIMessagePart<ai.UIDataTypes, ai.UITools>[] = []
    for (const [j, part] of message.parts.entries()) {
      const posKey = `${i}-${j}`
      const closePos = closedAt.get(posKey)
      if (closePos) {
        // Show the output in the opening card, with the input it streamed.
        const [closeMsgIdx, closePartIdx] = closePos.split("-").map(Number)
        const closePart = messages[closeMsgIdx].parts[closePartIdx]
        if (
          !ai.isToolUIPart(part) ||
          !ai.isToolUIPart(closePart) ||
          (closePart.state !== "output-available" &&
            closePart.state !== "output-error")
        ) {
          throw new Error(
            `Tool call parts do not match: ${JSON.stringify([part, closePart])}`
          )
        }
        newParts.push({ ...closePart, input: part.input })
        continue
      }
      if (ignorePos.has(posKey)) continue
      if (ai.isToolUIPart(part) && awaitingCard.has(part.toolCallId)) continue
      if (
        part.type === "data-approval-request" &&
        isApprovalCardArray(part.data)
      ) {
        const remaining = part.data.filter(
          ({ tool_call_id: toolCallId }) =>
            !traces.get(toolCallId)?.hasOutput &&
            !traces.get(toolCallId)?.isDecided &&
            traces.get(toolCallId)?.lastApprovalPos === posKey
        )
        if (remaining.length === 0) {
          continue
        }
        if (remaining.length !== part.data.length) {
          newParts.push({ ...part, data: remaining })
          continue
        }
      }
      // An output that closed an opened call already shows in the opening card.
      if (
        ai.isToolUIPart(part) &&
        (part.state === "output-available" || part.state === "output-error") &&
        traces.get(part.toolCallId)?.openPos
      ) {
        continue
      }
      newParts.push(part)
    }
    if (newParts.length > 0) {
      finalMessages.push({ ...message, parts: newParts })
    }
  }
  return mergeAdjacentApprovalRequests(finalMessages)
}

function isApprovalRequestPart(
  part: ai.UIMessagePart<ai.UIDataTypes, ai.UITools> | undefined
): part is ai.UIMessagePart<ai.UIDataTypes, ai.UITools> & {
  type: "data-approval-request"
  data: ApprovalCard[]
} {
  return (
    part?.type === "data-approval-request" &&
    "data" in part &&
    isApprovalCardArray(part.data)
  )
}

/**
 * Parallel calls stream one approval request each. Join back-to-back requests
 * so the calls can be decided together.
 */
function mergeAdjacentApprovalRequests(
  messages: ai.UIMessage[]
): ai.UIMessage[] {
  const merged: ai.UIMessage[] = []
  for (const message of messages) {
    const parts: ai.UIMessagePart<ai.UIDataTypes, ai.UITools>[] = []
    for (const part of message.parts) {
      const last = parts.at(-1)
      const previous = merged.at(-1)
      const target =
        last ??
        (previous?.role === message.role ? previous.parts.at(-1) : undefined)
      if (isApprovalRequestPart(part) && isApprovalRequestPart(target)) {
        const seen = new Set(target.data.map((a) => a.tool_call_id))
        const joined = {
          ...target,
          data: [
            ...target.data,
            ...part.data.filter((a) => !seen.has(a.tool_call_id)),
          ],
        }
        if (last) {
          parts[parts.length - 1] = joined
        } else if (previous) {
          merged[merged.length - 1] = {
            ...previous,
            parts: [...previous.parts.slice(0, -1), joined],
          }
        }
        continue
      }
      parts.push(part)
    }
    if (parts.length > 0) {
      merged.push({ ...message, parts })
    }
  }
  return merged
}
