import { type WorkflowActivity, workflowsGetWorkflowActivity } from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const WORKFLOW_ACTIVITY_QUERY_KEY = "workflow-activity"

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
