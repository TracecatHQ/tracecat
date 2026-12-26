"use client"

import {
  CircleAlertIcon,
  CircleCheckIcon,
  MousePointerClickIcon,
} from "lucide-react"
import {
  Trace,
  TraceCollapsible,
  TraceCollapsibleContent,
  TraceCollapsibleTrigger,
  TraceDescription,
  TraceIcon,
  TraceLine,
  type TraceStatus,
  TraceTitle,
} from "@/components/ui/trace"
import type { PeerMessageData, PeerNoticeData } from "@/lib/subagent-stream"

function formatNoticeStatus(status: string): {
  label: string
  traceStatus?: TraceStatus
  isError: boolean
} {
  switch (status) {
    case "completed":
      return { label: "completed", isError: false }
    case "max_turns":
      return {
        label: "reached turn limit",
        traceStatus: "error",
        isError: true,
      }
    case "overflow":
      return { label: "context overflow", traceStatus: "error", isError: true }
    case "cancelled":
      return { label: "cancelled", isError: false }
    case "failed":
      return { label: "failed", traceStatus: "error", isError: true }
    default:
      return { label: status, isError: false }
  }
}

/**
 * Single collapsed status line for a peer completion notice (`data-peer-notice`).
 * Expands to show the short excerpt or failure reason without splitting the turn.
 */
export function PeerNoticeLine({ notice }: { notice: PeerNoticeData }) {
  const { label, traceStatus, isError } = formatNoticeStatus(notice.status)
  const detail = notice.reason ?? notice.excerpt
  const icon = isError ? <CircleAlertIcon /> : <CircleCheckIcon />
  const line = (
    <TraceLine status={traceStatus}>
      <TraceIcon>{icon}</TraceIcon>
      <TraceTitle>
        {notice.peer} finished · {label}
      </TraceTitle>
      {typeof notice.chars === "number" && notice.chars > 0 ? (
        <TraceDescription>
          {notice.chars.toLocaleString()} chars
        </TraceDescription>
      ) : null}
    </TraceLine>
  )

  if (!detail) {
    return (
      <Trace data-testid="peer-notice-line" data-peer={notice.peer}>
        {line}
      </Trace>
    )
  }

  return (
    <Trace data-testid="peer-notice-line" data-peer={notice.peer}>
      <TraceCollapsible defaultOpen={false}>
        <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
        <TraceCollapsibleContent>
          <p className="whitespace-pre-wrap text-xs text-muted-foreground">
            {detail}
          </p>
        </TraceCollapsibleContent>
      </TraceCollapsible>
    </Trace>
  )
}

/**
 * Display-only agent-to-agent peer message (`data-peer-message`).
 *
 * Rendered visually distinct from a human user bubble with the authoritative
 * `from_peer` sender label so agent-authored text never reads as a user prompt.
 */
export function PeerMessagePart({ message }: { message: PeerMessageData }) {
  return (
    <div
      data-testid="peer-message"
      data-from-peer={message.from_peer}
      className="space-y-1 rounded-md border bg-muted/30 px-3 py-2"
    >
      <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <MousePointerClickIcon className="size-3.5 shrink-0" />
        <span>From {message.from_peer}</span>
      </div>
      <p className="whitespace-pre-wrap text-xs text-foreground">
        {message.text}
      </p>
    </div>
  )
}
