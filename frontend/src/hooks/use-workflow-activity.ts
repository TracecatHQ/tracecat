import { useEffect, useRef } from "react"
import {
  type WorkflowActivity,
  workflowExecutionsCreateWorkflowExecutionView,
  workflowsGetWorkflowActivity,
} from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Query key prefix for workflow activity. */
export const WORKFLOW_ACTIVITY_QUERY_KEY = "workflow-activity"

/**
 * Load a workflow's activity (edits, publishes, run views and runs) from the
 * last 7 days.
 */
export function useWorkflowActivity(workflowId: string | null | undefined) {
  const workspaceId = useWorkspaceId()
  const { data, isLoading, error } = useQuery<
    WorkflowActivity,
    TracecatApiError
  >({
    enabled: !!workflowId,
    queryKey: [WORKFLOW_ACTIVITY_QUERY_KEY, workspaceId, workflowId],
    queryFn: async () =>
      await workflowsGetWorkflowActivity({
        workspaceId,
        workflowId: workflowId ?? "",
      }),
  })
  return {
    activity: data,
    activityIsLoading: isLoading,
    activityError: error,
  }
}

/**
 * Record once per mount that the current user viewed a workflow execution.
 * Failures are ignored; this only feeds workflow activity and audit logs.
 */
export function useRecordWorkflowExecutionView(
  executionId: string | null | undefined
) {
  const workspaceId = useWorkspaceId()
  const recordedRef = useRef<string | null>(null)
  const { mutate } = useMutation({
    mutationFn: async (id: string) =>
      await workflowExecutionsCreateWorkflowExecutionView({
        workspaceId,
        executionId: id,
      }),
    // A just-started run can 404 until Temporal registers it.
    retry: (failureCount, error) =>
      (error as TracecatApiError | null)?.status === 404 && failureCount < 10,
    retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 4000),
    meta: { suppressErrorToast: true },
  })

  useEffect(() => {
    if (!executionId || recordedRef.current === executionId) {
      return
    }
    recordedRef.current = executionId
    mutate(executionId)
  }, [executionId, mutate])
}
