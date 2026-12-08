"use client"

import { useMemo } from "react"
import type { ResponseActionRead } from "@/client"
import { useAllResponseActions } from "@/hooks/use-response-actions"

/** A response action the comment composer can offer as a `/` command. */
export interface CommentWorkflowItem {
  /** Response action ID, sent as the comment's `response_action_id`. */
  id: string
  title: string
  /** Workflow alias, the registry action name of an action, or the slug of an agent. */
  alias: string | null
  kind: ResponseActionRead["kind"]
}

/** Keep the response actions a comment can run. */
export function toCommentWorkflowItems(
  responseActions: readonly ResponseActionRead[]
): CommentWorkflowItem[] {
  // The trigger consumer fails a comment whose workflow has no published
  // definition or whose action or agent is gone, so neither is offered.
  const runnable = responseActions.filter((item) =>
    item.kind === "workflow"
      ? item.workflow_published === true
      : item.available !== false
  )
  return runnable.map((item) => ({
    id: item.id,
    title: item.title,
    alias:
      (item.kind === "workflow"
        ? item.workflow_alias
        : (item.action_name ?? item.agent)) ?? null,
    kind: item.kind,
  }))
}

/**
 * Response actions a comment can trigger, as flat selector items.
 *
 * Fetches nothing while `enabled` is false so a composer without the case
 * add-ons entitlement or the `workflow:execute` scope makes no requests.
 */
export function useCommentWorkflows(
  workspaceId: string,
  enabled: boolean
): {
  items: CommentWorkflowItem[]
  isLoading: boolean
} {
  const { responseActions, isLoading } = useAllResponseActions(
    workspaceId,
    enabled
  )
  const items = useMemo(
    () => toCommentWorkflowItems(responseActions),
    [responseActions]
  )
  return { items, isLoading }
}
