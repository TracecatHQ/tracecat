"use client"

import {
  type ApiError,
  type DefendCatalogRead,
  type DefendTactic,
  type ResponseActionCall,
  type ResponseActionCreate,
  type ResponseActionKind,
  type ResponseActionRead,
  type ResponseActionSortBy,
  type ResponseActionsListResponseActionsResponse,
  responseActionsCreateResponseAction,
  responseActionsCreateResponseActionCheckRun,
  responseActionsCreateResponseActionRevertRun,
  responseActionsCreateResponseActionRun,
  responseActionsDeleteResponseAction,
  responseActionsListDefendCatalogTechniques,
  responseActionsListResponseActions,
  responseActionsUpdateResponseAction,
  type WorkflowExecutionCreateResponse,
} from "@/client"
import { invalidateOpenCaseActivity } from "@/lib/cases/invalidation"
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"

const RESPONSE_ACTIONS_PAGE_SIZE = 50
const RESPONSE_ACTIONS_PICKER_PAGE_SIZE = 200

/** Query parameter naming the response action open in the editor drawer. */
export const RESPONSE_ACTION_EDIT_PARAM = "edit"

/** Query key prefix shared by every response action query in a workspace. */
export function responseActionsQueryKey(workspaceId: string) {
  return ["response-actions", workspaceId] as const
}

/** Filters and ordering for the response actions list. */
export interface ResponseActionsListFilters {
  search?: string
  kind?: ResponseActionKind
  defendTactic?: DefendTactic
  /** True for those with a revert action, false for the rest. */
  revertible?: boolean
  sortBy?: ResponseActionSortBy
  descending?: boolean
}

/** Page through a workspace's response actions with server-side search, filter, and sort. */
export function useResponseActions(
  workspaceId: string,
  {
    search,
    kind,
    defendTactic,
    revertible,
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
      defendTactic ?? null,
      revertible ?? null,
      sortBy,
      descending,
    ],
    queryFn: async ({ pageParam }) =>
      await responseActionsListResponseActions({
        workspaceId,
        search: search || undefined,
        kind,
        defendTactic,
        revertible,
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
export function useDefendCatalog(workspaceId: string, enabled = true) {
  const { data, isLoading, error } = useQuery<DefendCatalogRead, ApiError>({
    queryKey: ["defend-techniques", workspaceId],
    queryFn: async () =>
      await responseActionsListDefendCatalogTechniques({ workspaceId }),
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
  const updateResponseActionAgent = useMutation<
    ResponseActionRead,
    ApiError,
    { responseActionId: string; agent: string; prompt: string }
  >({
    mutationFn: async ({ responseActionId, agent, prompt }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: { agent, prompt },
      }),
    onSuccess: invalidate,
  })
  const updateResponseActionCall = useMutation<
    ResponseActionRead,
    ApiError,
    {
      responseActionId: string
      kind: "revert" | "check"
      /** Null removes it. */
      call: ResponseActionCall | null
    }
  >({
    mutationFn: async ({ responseActionId, kind, call }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: kind === "revert" ? { revert: call } : { check: call },
      }),
    onSuccess: invalidate,
  })
  const updateResponseActionDetails = useMutation<
    ResponseActionRead,
    ApiError,
    {
      responseActionId: string
      /** Left out when the ref is unchanged: an in-use ref cannot change. */
      ref?: string
      title: string | null
      description: string | null
      defendTechniques: string[]
    }
  >({
    mutationFn: async ({
      responseActionId,
      ref,
      title,
      description,
      defendTechniques,
    }) =>
      await responseActionsUpdateResponseAction({
        workspaceId,
        responseActionId,
        requestBody: {
          ...(ref === undefined ? {} : { ref }),
          title,
          description,
          classification: { defend: defendTechniques },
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
    updateResponseActionAgent,
    updateResponseActionCall,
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
    onSuccess: async () => {
      // The run is recorded on its case; refresh the open case's activity.
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["case-task-workflow-runs"],
        }),
        invalidateOpenCaseActivity(queryClient),
      ])
    },
  })
}

/**
 * What a check of a response action is started from: a case task, before a
 * run, or a completed run, whose inputs and result the check reads.
 */
export type ResponseActionCheckRunTarget = { responseActionId: string } & (
  | { caseTaskId: string }
  | { wfExecId: string }
)

/**
 * Start the check of a run of a response action, before the run on behalf of
 * a case task, or after it from the completed run.
 */
export function useCheckResponseActionRun(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation<
    WorkflowExecutionCreateResponse,
    ApiError,
    ResponseActionCheckRunTarget
  >({
    mutationFn: async ({ responseActionId, ...of }) =>
      await responseActionsCreateResponseActionCheckRun({
        workspaceId,
        responseActionId,
        requestBody:
          "wfExecId" in of
            ? { wf_exec_id: of.wfExecId }
            : { case_task_id: of.caseTaskId },
      }),
    onSuccess: async () => {
      // The run is recorded on its case; refresh the open case's activity.
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["case-task-workflow-runs"],
        }),
        invalidateOpenCaseActivity(queryClient),
      ])
    },
  })
}

/** Revert a completed run of a response action by running its revert action. */
export function useRevertResponseActionRun(workspaceId: string) {
  const queryClient = useQueryClient()
  return useMutation<WorkflowExecutionCreateResponse, ApiError, string>({
    mutationFn: async (wfExecId) =>
      await responseActionsCreateResponseActionRevertRun({
        workspaceId,
        requestBody: { wf_exec_id: wfExecId },
      }),
    onSuccess: async () => {
      // The run is recorded on its case; refresh the open case's activity.
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["case-task-workflow-runs"],
        }),
        invalidateOpenCaseActivity(queryClient),
      ])
    },
  })
}
