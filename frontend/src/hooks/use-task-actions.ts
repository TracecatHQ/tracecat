"use client"

import {
  type ApiError,
  type TaskActionCreate,
  type TaskActionKind,
  type TaskActionRead,
  type TaskActionSortBy,
  type TaskActionsListTaskActionsResponse,
  taskActionsCreateTaskAction,
  taskActionsCreateTaskActionRun,
  taskActionsDeleteTaskAction,
  taskActionsListTaskActions,
  taskActionsUpdateTaskAction,
  type WorkflowExecutionCreateResponse,
} from "@/client"
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"

const TASK_ACTIONS_PAGE_SIZE = 50
const TASK_ACTIONS_PICKER_PAGE_SIZE = 200

/** Query key prefix shared by every task action query in a workspace. */
export function taskActionsQueryKey(workspaceId: string) {
  return ["task-actions", workspaceId] as const
}

/** Filters and ordering for the task actions list. */
export interface TaskActionsListFilters {
  search?: string
  kind?: TaskActionKind
  sortBy?: TaskActionSortBy
  descending?: boolean
}

/** Page through a workspace's task actions with server-side search, filter, and sort. */
export function useTaskActions(
  workspaceId: string,
  { search, kind, sortBy = "name", descending = false }: TaskActionsListFilters
) {
  const query = useInfiniteQuery<
    TaskActionsListTaskActionsResponse,
    ApiError,
    { pages: TaskActionsListTaskActionsResponse[] },
    readonly unknown[],
    string | null
  >({
    queryKey: [
      ...taskActionsQueryKey(workspaceId),
      "list",
      search ?? "",
      kind ?? null,
      sortBy,
      descending,
    ],
    queryFn: async ({ pageParam }) =>
      await taskActionsListTaskActions({
        workspaceId,
        search: search || undefined,
        kind,
        sortBy,
        descending,
        limit: TASK_ACTIONS_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    placeholderData: (previous) => previous,
  })
  const taskActions = query.data?.pages.flatMap((page) => page.items) ?? []
  return { ...query, taskActions }
}

/**
 * Every task action in the workspace, for the task picker and the comment
 * `/` menu. Fetches nothing while `enabled` is false.
 */
export function useAllTaskActions(workspaceId: string, enabled = true) {
  const { data, isLoading, error } = useQuery<TaskActionRead[], ApiError>({
    queryKey: [...taskActionsQueryKey(workspaceId), "all"],
    queryFn: async () => {
      const items: TaskActionRead[] = []
      let cursor: string | null | undefined
      do {
        const page = await taskActionsListTaskActions({
          workspaceId,
          limit: TASK_ACTIONS_PICKER_PAGE_SIZE,
          cursor,
        })
        items.push(...page.items)
        cursor = page.next_cursor
      } while (cursor)
      return items
    },
    enabled,
    staleTime: 60 * 1000,
  })
  return { taskActions: data ?? [], isLoading, error }
}

/** Create, update, and delete mutations for task actions. */
export function useTaskActionMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({
      queryKey: taskActionsQueryKey(workspaceId),
    })

  const createTaskAction = useMutation<
    TaskActionRead,
    ApiError,
    TaskActionCreate
  >({
    mutationFn: async (requestBody) =>
      await taskActionsCreateTaskAction({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })
  const updateTaskActionArgs = useMutation<
    TaskActionRead,
    ApiError,
    { taskActionId: string; args: Record<string, unknown> | null }
  >({
    mutationFn: async ({ taskActionId, args }) =>
      await taskActionsUpdateTaskAction({
        workspaceId,
        taskActionId,
        requestBody: { args },
      }),
    onSuccess: invalidate,
  })
  const deleteTaskAction = useMutation<void, ApiError, string>({
    mutationFn: async (taskActionId) =>
      await taskActionsDeleteTaskAction({ workspaceId, taskActionId }),
    onSuccess: invalidate,
  })
  return { createTaskAction, updateTaskActionArgs, deleteTaskAction }
}

/** Start a run of a task action on behalf of a case task. */
export function useRunTaskAction(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation<
    WorkflowExecutionCreateResponse,
    ApiError,
    { taskActionId: string; caseTaskId: string }
  >({
    mutationFn: async ({ taskActionId, caseTaskId }) =>
      await taskActionsCreateTaskActionRun({
        workspaceId,
        taskActionId,
        requestBody: { case_task_id: caseTaskId },
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["case-task-workflow-runs"] }),
  })
}
