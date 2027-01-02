"use client"

import Link from "next/link"
import type { ToolCallRead } from "@/client"
import { KnowledgeEntryIcon } from "@/components/cases/knowledge-entry-icon"
import { Skeleton } from "@/components/ui/skeleton"
import { useCaseTriageToolCall } from "@/hooks/use-case-triage"
import { useKnowledgeEntry } from "@/hooks/use-knowledge"
import {
  SEARCH_KNOWLEDGE_TOOL,
  type ShownKnowledgeEntry,
  shownKnowledgeEntries,
} from "@/lib/knowledge"

/** Whether a call is a knowledge search that returned something to list. */
export function isKnowledgeSearch(call: ToolCallRead): boolean {
  return (
    call.tool_name === SEARCH_KNOWLEDGE_TOOL &&
    call.status === "completed" &&
    call.result_kind !== "empty"
  )
}

/** Props for {@link TriageKnowledgeResults}. */
export interface TriageKnowledgeResultsProps {
  caseId: string
  workspaceId: string
  call: ToolCallRead
}

/**
 * The entries a knowledge search showed the agent, each with what it matched
 * on. The call stores IDs only, so titles are the entries as they are now.
 */
export function TriageKnowledgeResults({
  caseId,
  workspaceId,
  call,
}: TriageKnowledgeResultsProps) {
  const { toolCall, toolCallIsLoading, toolCallError } = useCaseTriageToolCall({
    workspaceId,
    caseId,
    toolCallId: call.id,
    enabled: true,
  })
  if (toolCallIsLoading) {
    return <Skeleton className="h-6 w-full" />
  }
  const shown = shownKnowledgeEntries(toolCall?.result)
  if (toolCallError || shown === null) {
    return (
      <p className="text-muted-foreground">
        The entries could not be loaded. Open the raw call to see the result.
      </p>
    )
  }
  if (shown.length === 0) {
    return <p className="text-muted-foreground">No entries matched</p>
  }
  return (
    <ul aria-label="Knowledge entries shown" className="flex flex-col gap-1">
      {shown.map((item) => (
        <KnowledgeResult key={item.id} workspaceId={workspaceId} item={item} />
      ))}
    </ul>
  )
}

function KnowledgeResult({
  workspaceId,
  item,
}: {
  workspaceId: string
  item: ShownKnowledgeEntry
}) {
  const { entry, entryIsLoading } = useKnowledgeEntry({
    workspaceId,
    entryId: item.id,
  })
  if (entryIsLoading) {
    return (
      <li>
        <Skeleton className="h-5 w-2/3" />
      </li>
    )
  }
  const editedSince =
    entry !== undefined &&
    item.updatedAt !== null &&
    new Date(entry.updated_at).getTime() > new Date(item.updatedAt).getTime()
  return (
    <li className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
      {entry ? (
        <>
          <KnowledgeEntryIcon entry={entry} className="size-5" />
          <Link
            href={`/workspaces/${workspaceId}/cases/knowledge?entry=${encodeURIComponent(entry.id)}`}
            className="min-w-0 break-words rounded-sm font-medium underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          >
            {entry.title}
          </Link>
        </>
      ) : (
        <span className="text-muted-foreground">
          An entry that is no longer available
        </span>
      )}
      {item.matchedOn.length > 0 ? (
        <span className="text-muted-foreground">
          matched on{" "}
          <span className="break-all font-mono text-[11px] text-foreground">
            {item.matchedOn.join(", ")}
          </span>
        </span>
      ) : null}
      {editedSince ? (
        <span className="text-muted-foreground">(edited since this run)</span>
      ) : null}
    </li>
  )
}
