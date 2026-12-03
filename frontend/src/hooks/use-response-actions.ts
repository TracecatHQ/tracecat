"use client"

import {
  type ApiError,
  type D3FENDCatalogRead,
  type D3FENDTactic,
  type ResponseActionCreate,
  type ResponseActionKind,
  type ResponseActionRead,
  type ResponseActionSortBy,
  type ResponseActionsListResponseActionsResponse,
  responseActionsCreateResponseAction,
  responseActionsCreateResponseActionRun,
  responseActionsDeleteResponseAction,
  responseActionsListD3FendCatalogTechniques,
  responseActionsListResponseActions,
  responseActionsUpdateResponseAction,
  type WorkflowExecutionCreateResponse,
} from "@/client"
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"

const RESPONSE_ACTIONS_PAGE_SIZE = 50
const RESPONSE_ACTIONS_PICKER_PAGE_SIZE = 200

/** Query key prefix shared by every response action query in a workspace. */
export function responseActionsQueryKey(workspaceId: string) {
  return ["response-actions", workspaceId] as const
}

/** Filters and ordering for the response actions list. */
export interface ResponseActionsListFilters {
  search?: string
  kind?: ResponseActionKind
  d3fendTactic?: D3FENDTactic
  sortBy?: ResponseActionSortBy
  descending?: boolean
}

/** Page through a workspace's response actions with server-side search, filter, and sort. */
export function useResponseActions(
  workspaceId: string,
  {
    search,
    kind,
    d3fendTactic,
    sortBy = "name",
    descending = false,
  }: ResponseActionsListFilters
) {
  const query = useInfiniteQuery<
    ResponseActionsListResponseActionsResponse,
    ApiError,
    { pages: ResponseActionsListResponseActionsResponse[] },
    readonly unknown[],
    string | null
  >({
    queryKey: [
      ...responseActionsQueryKey(workspaceId),
      "list",
      search ?? "",
      kind ?? null,
      d3fendTactic ?? null,
      sortBy,
      descending,
    ],
    queryFn: async ({ pageParam }) =>
      await responseActionsListResponseActions({
        workspaceId,
        search: search || undefined,
        kind,
        d3FendTactic: d3fendTactic,
        sortBy,
        descending,
        limit: RESPONSE_ACTIONS_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    placeholderData: (previous) => previous,
  })
  const responseActions = query.data?.pages.flatMap((page) => page.items) ?? []
  return { ...query, responseActions }
}

/**
 * Every response action in the workspace, for the task picker and the comment
 * `/` menu. Fetches nothing while `enabled` is false.
 */
export function useAllResponseActions(workspaceId: string, enabled = true) {
  const { data, isLoading, error } = useQuery<ResponseActionRead[], ApiError>({
    queryKey: [...responseActionsQueryKey(workspaceId), "all"],
    queryFn: async () => {
      const items: ResponseActionRead[] = []
      let cursor: string | null | undefined
      do {
        const page = await responseActionsListResponseActions({
          workspaceId,
          limit: RESPONSE_ACTIONS_PICKER_PAGE_SIZE,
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
  return { responseActions: data ?? [], isLoading, error }
}

/**
 * The MITRE D3FEND techniques bundled with the server, in matrix order.
 * Fetches nothing while `enabled` is false.
 */
export function useD3fendCatalog(workspaceId: string, enabled = true) {
  const { data, isLoading, error } = useQuery<D3FENDCatalogRead, ApiError>({
    queryKey: ["d3fend-techniques", workspaceId],
    queryFn: async () =>
      await responseActionsListD3FendCatalogTechniques({ workspaceId }),
    enabled,
    // The catalog only changes with a server upgrade
    staleTime: Number.POSITIVE_INFINITY,
  })
  return { catalog: data, isLoading, error }
}

/** Create, update, and delete mutations for response actions. */
export function useResponseActionMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({
      queryKey: responseActionsQueryKey(workspaceId),
    })

  const createResponseAction = useMutation<
    ResponseActionRead,
    ApiError,
    ResponseActionCreate
  >({
    mutationFn: async (requestBody) =>
      await responseActionsCreateResponseAction({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })
  const updateResponseActionArgs = useMutation<
    ResponseActionRead,
    ApiError,
    { responseActionId: string; args: Record<string, unknown> | null }
  >({
    mutationFn: async ({ responseActionId, args }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: { args },
      }),
    onSuccess: invalidate,
  })
  const updateResponseActionDetails = useMutation<
    ResponseActionRead,
    ApiError,
    {
      responseActionId: string
      title: string | null
      description: string | null
      d3fendTechniques: string[]
    }
  >({
    mutationFn: async ({
      responseActionId,
      title,
      description,
      d3fendTechniques,
    }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: {
          title,
          description,
          d3fend_techniques: d3fendTechniques,
        },
      }),
    onSuccess: invalidate,
  })
  const updateResponseActionIcon = useMutation<
    ResponseActionRead,
    ApiError,
    { responseActionId: string; icon: string | null; iconColor: string | null }
  >({
    mutationFn: async ({ responseActionId, icon, iconColor }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: { icon, icon_color: iconColor },
      }),
    onSuccess: invalidate,
  })
  const deleteResponseAction = useMutation<void, ApiError, string>({
    mutationFn: async (responseActionId) =>
      await responseActionsDeleteResponseAction({
        workspaceId,
        responseActionId,
      }),
    onSuccess: invalidate,
  })
  return {
    createResponseAction,
    updateResponseActionArgs,
    updateResponseActionDetails,
    updateResponseActionIcon,
    deleteResponseAction,
  }
}

/** Start a run of a response action on behalf of a case task. */
export function useRunResponseAction(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation<
    WorkflowExecutionCreateResponse,
    ApiError,
    { responseActionId: string; caseTaskId: string }
  >({
    mutationFn: async ({ responseActionId, caseTaskId }) =>
      await responseActionsCreateResponseActionRun({
        workspaceId,
        responseActionId,
        requestBody: { case_task_id: caseTaskId },
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["case-task-workflow-runs"] }),
  })
}
