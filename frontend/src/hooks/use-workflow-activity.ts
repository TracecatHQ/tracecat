import { type WorkflowActivity, workflowsGetWorkflowActivity } from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const WORKFLOW_ACTIVITY_QUERY_KEY = "workflow-activity"

/**
 * Load a workflow's activity (edits, publishes, run views and runs) from the
 * last 7 days.
 */
export function useWorkflowActivity(workflowId: string) {
  const workspaceId = useWorkspaceId()
  const { data, isLoading, error } = useQuery<
    WorkflowActivity,
    TracecatApiError
  >({
    queryKey: [WORKFLOW_ACTIVITY_QUERY_KEY, workspaceId, workflowId],
    queryFn: async () =>
      await workflowsGetWorkflowActivity({
        workspaceId,
        workflowId,
      }),
    staleTime: 60 * 1000,
    refetchOnWindowFocus: false,
  })
  return {
    activity: data,
    activityIsLoading: isLoading,
    activityError: error,
  }
}
