import { useMemo } from "react"
import {
  type WorkflowActivityPage,
  workflowsGetWorkflowActivity,
} from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useInfiniteQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const WORKFLOW_ACTIVITY_QUERY_KEY = "workflow-activity"
const WORKFLOW_ACTIVITY_PAGE_SIZE = 50

/**
 * Load a workflow's activity (edits, publishes, run views and runs) from the
 * last 7 days, one page at a time.
 */
export function useWorkflowActivity(workflowId: string) {
  const workspaceId = useWorkspaceId()
  const query = useInfiniteQuery<
    WorkflowActivityPage,
    TracecatApiError,
    { pages: WorkflowActivityPage[] },
    readonly unknown[],
    string | null
  >({
    queryKey: [WORKFLOW_ACTIVITY_QUERY_KEY, workspaceId, workflowId],
    queryFn: async ({ pageParam }) =>
      await workflowsGetWorkflowActivity({
        workspaceId,
        workflowId,
        limit: WORKFLOW_ACTIVITY_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    refetchOnWindowFocus: false,
  })
  const pages = query.data?.pages
  const activityItems = useMemo(
    () => pages?.flatMap((page) => page.items),
    [pages]
  )
  const activityUsers = useMemo(
    () => pages?.flatMap((page) => page.users),
    [pages]
  )
  return {
    activityItems,
    activityUsers,
    activityIsLoading: query.isLoading,
    activityError: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    isFetchNextPageError: query.isFetchNextPageError,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}
