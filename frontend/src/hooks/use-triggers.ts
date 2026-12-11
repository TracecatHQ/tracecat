"use client"

import {
  type EventSourceCreate,
  type EventSourceRead,
  type EventSourceUpdate,
  type ManagedSnsSettingsRead,
  type TriggerBindingCreate,
  type TriggerBindingRead,
  type TriggerBindingUpdate,
  type TriggerCreate,
  type TriggerKind,
  type TriggerRead,
  type TriggerStatus,
  type TriggersListTriggersData,
  type TriggerUpdate,
  triggersCreateEventSource,
  triggersCreateTrigger,
  triggersCreateTriggerBinding,
  triggersDeleteEventSource,
  triggersDeleteTrigger,
  triggersDeleteTriggerBinding,
  triggersGetEventSource,
  triggersGetManagedSnsSettings,
  triggersGetTrigger,
  triggersListEventSources,
  triggersListTriggers,
  triggersUpdateEventSource,
  triggersUpdateTrigger,
  triggersUpdateTriggerBinding,
} from "@/client"
import { retryHandler, type TracecatApiError } from "@/lib/errors"
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

const TRIGGERS_PAGE_SIZE = 50
// The API's page cap. Sources are one per SNS topic, so a workspace has few.
const SOURCES_PAGE_SIZE = 200
const NO_WORKFLOW_IDS: ReadonlySet<string> = new Set()

/** The query key prefix of every trigger read in a workspace. */
export function triggersQueryKey(workspaceId: string) {
  return ["workspace-triggers", workspaceId] as const
}

function eventSourcesQueryKey(workspaceId: string) {
  return ["workspace-event-sources", workspaceId] as const
}

/** What the Triggers tab narrows its list by. Each one is optional. */
export interface TriggerListFilters {
  kind?: TriggerKind
  status?: TriggerStatus
  /** Part of the name, any case. */
  search?: string
  /** One target at most: a workflow (any ID form) or an agent preset. */
  workflowId?: string
  agentPresetId?: string
  /** Sort by this field instead of newest first; ties stay newest first. */
  orderBy?: TriggerOrderBy
  /** Default: ascending for `orderBy`, newest first without it. */
  sort?: TriggerSortDirection
}

/** A field the list sorts by besides creation time (the default). */
export type TriggerOrderBy = Exclude<
  NonNullable<TriggersListTriggersData["orderBy"]>,
  "created_at"
>
/** Which way `TriggerOrderBy` sorts. */
export type TriggerSortDirection = NonNullable<TriggersListTriggersData["sort"]>

/** The kind a list query key's filters (its 4th part) ask for. */
function kindOf(filters: unknown): TriggerKind | undefined {
  if (typeof filters !== "object" || filters === null) {
    return undefined
  }
  return (filters as TriggerListFilters).kind
}

/**
 * Lists a workspace's triggers newest first (or as `filters.orderBy` says),
 * each with its config and targets, one page at a time. `counts` is the workspace's listable triggers
 * per kind, whatever the filters.
 */
export function useTriggers(
  workspaceId: string,
  {
    enabled = true,
    filters = {},
  }: { enabled?: boolean; filters?: TriggerListFilters } = {}
) {
  const { kind, status, search, workflowId, agentPresetId, orderBy, sort } =
    filters
  const query = useInfiniteQuery({
    queryKey: [
      ...triggersQueryKey(workspaceId),
      "list",
      { kind, status, search, workflowId, agentPresetId, orderBy, sort },
    ],
    queryFn: async ({ pageParam }) =>
      await triggersListTriggers({
        workspaceId,
        limit: TRIGGERS_PAGE_SIZE,
        cursor: pageParam,
        kind,
        status,
        search: search || undefined,
        workflowId,
        agentPresetId,
        orderBy,
        sort,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    enabled: enabled && Boolean(workspaceId),
    // While another filter loads, keep the rows. While another kind loads,
    // keep only the counts and plan note (so the tab row stays), not rows
    // of the wrong kind. Never keep another workspace's: the page stays
    // mounted across a workspace switch.
    placeholderData: (previous, previousQuery) => {
      if (!previous || previousQuery?.queryKey[1] !== workspaceId) {
        return undefined
      }
      if (kindOf(previousQuery.queryKey[3]) === kind) {
        return previous
      }
      return {
        pages: previous.pages.slice(0, 1).map((page) => ({
          ...page,
          items: [],
          has_more: false,
          next_cursor: null,
        })),
        pageParams: previous.pageParams.slice(0, 1),
      }
    },
    retry: retryHandler,
    meta: { suppressErrorToast: true },
  })
  return {
    triggers: query.data?.pages.flatMap((page) => page.items) ?? [],
    // Triggers the plan hides, counted per kind. Every page counts the same
    // filters, so the first page's count holds for the whole list.
    locked: query.data?.pages[0]?.locked ?? [],
    counts: query.data?.pages[0]?.counts,
    isLoading: query.isLoading,
    isPlaceholderData: query.isPlaceholderData,
    error: query.error as TracecatApiError | null,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: query.fetchNextPage,
  }
}

/**
 * The workflows (short IDs) whose webhook or case trigger is already a
 * trigger, reading every page of that kind: a create for one of them is
 * refused.
 */
export function useTriggeredWorkflowIds(
  workspaceId: string,
  kind: "webhook" | "case_trigger",
  { enabled = true }: { enabled?: boolean } = {}
) {
  const { data } = useQuery<ReadonlySet<string>, TracecatApiError>({
    queryKey: [...triggersQueryKey(workspaceId), "workflow-ids", kind],
    queryFn: async () => {
      const ids = new Set<string>()
      let cursor: string | null = null
      do {
        const page = await triggersListTriggers({
          workspaceId,
          kind,
          // The API's page cap: there is at most one per workflow.
          limit: 200,
          cursor,
        })
        for (const trigger of page.items) {
          if ("workflow_id" in trigger.config && trigger.config.workflow_id) {
            ids.add(workflowUuidToShortId(trigger.config.workflow_id))
          }
        }
        cursor = page.has_more ? (page.next_cursor ?? null) : null
      } while (cursor)
      return ids
    },
    enabled: enabled && Boolean(workspaceId),
    retry: retryHandler,
    // Marking is a hint: the create still refuses a duplicate.
    meta: { suppressErrorToast: true },
  })
  return data ?? NO_WORKFLOW_IDS
}

/** Reads one trigger with its config and targets. */
export function useTrigger(
  workspaceId: string,
  triggerId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
) {
  return useQuery<TriggerRead, TracecatApiError>({
    queryKey: [...triggersQueryKey(workspaceId), triggerId],
    queryFn: async () =>
      await triggersGetTrigger({ workspaceId, triggerId: triggerId ?? "" }),
    enabled: enabled && Boolean(workspaceId && triggerId),
    retry: retryHandler,
  })
}

/**
 * Lists every event source in a workspace, reading all pages: a picker that
 * missed one would leave its topic unusable (one source per topic).
 */
export function useEventSources(
  workspaceId: string,
  { enabled = true }: { enabled?: boolean } = {}
) {
  const { data, isLoading, error } = useQuery<
    EventSourceRead[],
    TracecatApiError
  >({
    queryKey: [...eventSourcesQueryKey(workspaceId), "all"],
    queryFn: async () => {
      const sources: EventSourceRead[] = []
      let cursor: string | null = null
      do {
        const page = await triggersListEventSources({
          workspaceId,
          limit: SOURCES_PAGE_SIZE,
          cursor,
        })
        sources.push(...page.items)
        cursor = page.has_more ? (page.next_cursor ?? null) : null
      } while (cursor)
      return sources
    },
    enabled: enabled && Boolean(workspaceId),
    retry: retryHandler,
  })
  return { sources: data ?? [], isLoading, error }
}

// How often an open source is read again while Tracecat creates its topic, and
// (slower) while it may recover on its own from a failure.
const PROVISIONING_POLL_MS = 5_000
const RECOVERY_POLL_MS = 30_000

/**
 * Whether Tracecat may still change `source` on its own: provisioning that is
 * pending or failed (the background worker retries failed sources), or a
 * managed source whose own subscription is not confirmed yet.
 */
export function isEventSourceSettingUp(
  source: EventSourceRead | undefined
): boolean {
  if (!source) {
    return false
  }
  const provisioning = source.provisioning_status ?? "ready"
  if (provisioning === "pending" || provisioning === "failed") {
    return true
  }
  return (
    source.kind === "aws_sns_managed" &&
    provisioning === "ready" &&
    source.subscription_status !== "confirmed"
  )
}

/**
 * Reads one event source, with its endpoint URL and subscription state.
 * Reads it again every 5 s while Tracecat creates its topic, and every 30 s
 * while it may still recover on its own, so a managed source's topic ARN and
 * state show up without a reload.
 */
export function useEventSource(
  workspaceId: string,
  sourceId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
) {
  return useQuery<EventSourceRead, TracecatApiError>({
    queryKey: [...eventSourcesQueryKey(workspaceId), sourceId],
    queryFn: async () =>
      await triggersGetEventSource({ workspaceId, sourceId: sourceId ?? "" }),
    enabled: enabled && Boolean(workspaceId && sourceId),
    refetchInterval: (query) => {
      const source = query.state.data
      if (!isEventSourceSettingUp(source)) {
        return false
      }
      return source?.provisioning_status === "pending"
        ? PROVISIONING_POLL_MS
        : RECOVERY_POLL_MS
    },
    retry: retryHandler,
  })
}

/**
 * Whether this deployment can create managed SNS sources, and in which
 * regions. Deployment settings, so it is read once per workspace and session,
 * outside the event source keys that mutations refresh.
 */
export function useManagedSnsSettings(
  workspaceId: string,
  { enabled = true }: { enabled?: boolean } = {}
) {
  return useQuery<ManagedSnsSettingsRead, TracecatApiError>({
    queryKey: ["managed-sns-settings", workspaceId],
    queryFn: async () => await triggersGetManagedSnsSettings({ workspaceId }),
    enabled: enabled && Boolean(workspaceId),
    staleTime: Number.POSITIVE_INFINITY,
    retry: retryHandler,
  })
}

/**
 * Mutations for triggers, their targets and event sources.
 *
 * Callers own the error feedback (`mutateAsync` in a try/catch), because the
 * shared pipeline swallows 403s and these pages must explain a missing scope.
 */
export function useTriggerMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const meta = { suppressErrorToast: true }

  function invalidateTriggers() {
    return Promise.all([
      queryClient.invalidateQueries({
        queryKey: triggersQueryKey(workspaceId),
      }),
      // A schedule trigger is a workflow schedule: the workflow page's
      // Schedules panel (`useSchedules`) shows the same rows.
      queryClient.invalidateQueries({
        predicate: (query) => query.queryKey[1] === "schedules",
      }),
      // A webhook trigger is a workflow's webhook: the workflow page reads it
      // from the workflow (`["workflow", id]`).
      queryClient.invalidateQueries({
        predicate: (query) => query.queryKey[0] === "workflow",
      }),
      // A case trigger trigger is a workflow's case trigger, which the
      // workflow page reads on its own (`["case-trigger", ...]`).
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === "case-trigger" &&
          query.queryKey[1] === workspaceId,
      }),
    ])
  }

  function invalidateSources() {
    return Promise.all([
      queryClient.invalidateQueries({
        queryKey: eventSourcesQueryKey(workspaceId),
      }),
      // Trigger reads carry the source name.
      invalidateTriggers(),
    ])
  }

  const createTrigger = useMutation<
    TriggerRead,
    TracecatApiError,
    TriggerCreate
  >({
    mutationFn: async (requestBody) =>
      await triggersCreateTrigger({ workspaceId, requestBody }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const updateTrigger = useMutation<
    TriggerRead,
    TracecatApiError,
    { triggerId: string; requestBody: TriggerUpdate }
  >({
    mutationFn: async ({ triggerId, requestBody }) =>
      await triggersUpdateTrigger({ workspaceId, triggerId, requestBody }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const deleteTrigger = useMutation<void, TracecatApiError, string>({
    mutationFn: async (triggerId) =>
      await triggersDeleteTrigger({ workspaceId, triggerId }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const createBinding = useMutation<
    TriggerBindingRead,
    TracecatApiError,
    { triggerId: string; requestBody: TriggerBindingCreate }
  >({
    mutationFn: async ({ triggerId, requestBody }) =>
      await triggersCreateTriggerBinding({
        workspaceId,
        triggerId,
        requestBody,
      }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const updateBinding = useMutation<
    TriggerBindingRead,
    TracecatApiError,
    { triggerId: string; bindingId: string; requestBody: TriggerBindingUpdate }
  >({
    mutationFn: async ({ triggerId, bindingId, requestBody }) =>
      await triggersUpdateTriggerBinding({
        workspaceId,
        triggerId,
        bindingId,
        requestBody,
      }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const deleteBinding = useMutation<
    void,
    TracecatApiError,
    { triggerId: string; bindingId: string }
  >({
    mutationFn: async ({ triggerId, bindingId }) =>
      await triggersDeleteTriggerBinding({ workspaceId, triggerId, bindingId }),
    onSuccess: invalidateTriggers,
    meta,
  })

  const createEventSource = useMutation<
    EventSourceRead,
    TracecatApiError,
    EventSourceCreate
  >({
    mutationFn: async (requestBody) =>
      await triggersCreateEventSource({ workspaceId, requestBody }),
    onSuccess: invalidateSources,
    meta,
  })

  const updateEventSource = useMutation<
    EventSourceRead,
    TracecatApiError,
    { sourceId: string; requestBody: EventSourceUpdate }
  >({
    mutationFn: async ({ sourceId, requestBody }) =>
      await triggersUpdateEventSource({ workspaceId, sourceId, requestBody }),
    onSuccess: invalidateSources,
    meta,
  })

  const deleteEventSource = useMutation<void, TracecatApiError, string>({
    mutationFn: async (sourceId) =>
      await triggersDeleteEventSource({ workspaceId, sourceId }),
    onSuccess: invalidateSources,
    meta,
  })

  return {
    createTrigger,
    updateTrigger,
    deleteTrigger,
    createBinding,
    updateBinding,
    deleteBinding,
    createEventSource,
    updateEventSource,
    deleteEventSource,
  }
}
