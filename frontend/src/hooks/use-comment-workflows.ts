"use client"

import { useMemo } from "react"
import type { TaskActionRead } from "@/client"
import { useAllTaskActions } from "@/hooks/use-task-actions"

/** A task action the comment composer can offer as a `/` command. */
export interface CommentWorkflowItem {
  /** Task action ID, sent as the comment's `task_action_id`. */
  id: string
  title: string
  /** Workflow alias, or the registry action name for an action. */
  alias: string | null
  kind: TaskActionRead["kind"]
}

/** Keep the task actions a comment can run. */
export function toCommentWorkflowItems(
  taskActions: readonly TaskActionRead[]
): CommentWorkflowItem[] {
  // The trigger consumer fails a comment whose workflow has no published
  // definition or whose action left the registry, so neither is offered.
  const runnable = taskActions.filter((item) =>
    item.kind === "workflow"
      ? item.workflow_published === true
      : item.available !== false
  )
  return runnable.map((item) => ({
    id: item.id,
    title: item.title,
    alias:
      (item.kind === "workflow" ? item.workflow_alias : item.action_name) ??
      null,
    kind: item.kind,
  }))
}

/**
 * Task actions a comment can trigger, as flat selector items.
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
  const { taskActions, isLoading } = useAllTaskActions(workspaceId, enabled)
  const items = useMemo(
    () => toCommentWorkflowItems(taskActions),
    [taskActions]
  )
  return { items, isLoading }
}
