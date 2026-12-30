"use client"

import { useEffect, useMemo, useRef, useState } from "react"
import {
  type AgentSessionItemStatus,
  type AgentSessionSearchItem,
  type AgentSessionsGetSessionVercelResponse,
  type AgentSessionsSearchSessionsResponse,
  agentSessionsGetSessionVercel,
  agentSessionsSearchSessions,
  approvalsDeleteApproval,
} from "@/client"
import { useAuth } from "@/hooks/use-auth"
import { useDebounce } from "@/hooks/use-debounce"
import {
  type AgentDerivedStatus,
  type AgentStatusTone,
  getAgentStatusMetadata,
  type SessionListItem,
} from "@/lib/agents"
import { getPendingApprovalIds, toUIMessage } from "@/lib/chat"
import { retryHandler, type TracecatApiError } from "@/lib/errors"
import {
  type InfiniteData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"
import {
  resolveSessionDateFilter,
  type SessionFilters,
  type SessionOrderBy,
} from "@/lib/sessions"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Inputs to {@link useSessions}. The page owns filters and sort. */
export interface UseSessionsOptions {
  filters: SessionFilters
  orderBy: SessionOrderBy
  sort: "asc" | "desc"
  enabled?: boolean
  autoRefresh?: boolean
  caseId?: string | null
  /** Only the viewer's chats: created by them or sent a message in. */
  participating?: boolean
  /** Session to open at first, when the filtered list holds it. */
  initialSelectedId?: string | null
}

/** How often the sessions list, and the chats list, poll for new sessions. */
export const SESSIONS_POLL_MS = 3000

/** Sessions fetched per page of the sessions list. */
const SESSIONS_PAGE_SIZE = 50

/** Pages loaded at most while looking for the session a link names. */
const LINKED_SESSION_MAX_PAGES = 10

/** Result of {@link useSessions}. */
export interface UseSessionsResult {
  sessions: SessionListItem[]
  selectedId: string | null
  selectedSession: SessionListItem | null
  setSelectedId: (id: string | null) => void
  isLoading: boolean
  error: Error | null
  hasMore: boolean
  isLoadingMore: boolean
  loadMore: () => void
}

/**
 * Maps AgentSessionItemStatus to the derived status and display properties used by the UI.
 */
const TEMPORAL_DERIVED_STATUSES = new Set<AgentDerivedStatus>([
  "RUNNING",
  "CONTINUED_AS_NEW",
  "FAILED",
  "TIMED_OUT",
  "TERMINATED",
  "COMPLETED",
  "CANCELED",
  "UNKNOWN",
])

function mapItemStatusToAgentStatus(
  status: AgentSessionItemStatus,
  temporalStatusRaw: string | null
): {
  derivedStatus: SessionListItem["derivedStatus"]
  statusLabel: string
  statusPriority: number
  statusTone: AgentStatusTone
} {
  if (
    temporalStatusRaw &&
    TEMPORAL_DERIVED_STATUSES.has(temporalStatusRaw as AgentDerivedStatus) &&
    status !== "pending"
  ) {
    const temporalStatus = temporalStatusRaw as AgentDerivedStatus
    const metadata = getAgentStatusMetadata(temporalStatus)
    return {
      derivedStatus: temporalStatus,
      statusLabel: metadata.label,
      statusPriority: metadata.priority,
      statusTone: metadata.tone,
    }
  }
  switch (status) {
    case "pending":
      return {
        derivedStatus: "PENDING_APPROVAL",
        statusLabel: "Pending approvals",
        statusPriority: 0,
        statusTone: "warning",
      }
    case "failed":
      return {
        derivedStatus: "FAILED",
        statusLabel: "Failed",
        statusPriority: 1,
        statusTone: "danger",
      }
    case "completed":
      return {
        derivedStatus: "COMPLETED",
        statusLabel: "Completed",
        statusPriority: 7,
        statusTone: "success",
      }
    default:
      return {
        derivedStatus: "UNKNOWN",
        statusLabel: "Unknown",
        statusPriority: 8,
        statusTone: "neutral",
      }
  }
}

/**
 * Converts an AgentSessionSearchItem to the SessionListItem format expected by UI components.
 * This bridges the session search API with sessions UI components.
 */
export function searchItemToSessionListItem(
  item: AgentSessionSearchItem
): SessionListItem {
  const temporalStatusRaw =
    typeof item.metadata?.temporal_status === "string"
      ? item.metadata.temporal_status
      : null
  const statusInfo = mapItemStatusToAgentStatus(item.status, temporalStatusRaw)

  return {
    // Core session fields - use source_id as the session identifier
    id: item.source_id,
    title: item.title,
    entity_type: (item.metadata?.entity_type as string) ?? "workflow",
    entity_id: (item.metadata?.entity_id as string) ?? null,
    created_at: item.created_at,
    updated_at: item.updated_at,

    // Workflow metadata from search item
    parent_workflow: item.workflow
      ? {
          id: item.workflow.id,
          title: item.workflow.title,
          alias: item.workflow.alias,
          wf_exec_id: item.workflow.wf_exec_id,
        }
      : null,
    trigger: item.trigger ?? null,
    created_by: item.created_by ?? null,

    statusGroup: item.status_group,
    // Status fields derived from session status
    ...statusInfo,
    pendingApprovalCount:
      (item.metadata?.pending_count as number) ??
      (item.status === "pending" ? 1 : 0),
    lastError:
      typeof item.metadata?.last_error === "string"
        ? item.metadata.last_error
        : null,
    channelThread: item.channel_thread ?? null,
    tools: stringList(item.metadata?.tools),
    mcpIntegrations: stringList(item.metadata?.mcp_integrations),
  }
}

function stringList(value: unknown): string[] | undefined {
  return Array.isArray(value)
    ? value.filter((entry): entry is string => typeof entry === "string")
    : undefined
}

/**
 * Fallback list item for a deep-linked session fetched directly when it lies
 * beyond the pagination seek cap.
 */
function vercelSessionToListItem(
  chat: AgentSessionsGetSessionVercelResponse
): SessionListItem {
  const createdById = "created_by" in chat ? chat.created_by : chat.user_id
  const lastError = "last_error" in chat ? (chat.last_error ?? null) : null
  const pendingApprovalCount = getPendingApprovalIds(
    (chat.messages ?? []).map(toUIMessage)
  ).size
  let derivedStatus: AgentDerivedStatus = "UNKNOWN"
  let statusGroup: SessionListItem["statusGroup"] = "completed"
  let statusLabel = ""
  if (pendingApprovalCount > 0) {
    derivedStatus = "PENDING_APPROVAL"
    statusGroup = "approval_required"
    statusLabel = getAgentStatusMetadata("PENDING_APPROVAL").label
  } else if (lastError) {
    derivedStatus = "FAILED"
    statusGroup = "error"
    statusLabel = getAgentStatusMetadata("FAILED").label
  }
  const metadata = getAgentStatusMetadata(derivedStatus)
  return {
    id: chat.id,
    title: chat.title,
    entity_type: chat.entity_type,
    entity_id: chat.entity_id ?? null,
    created_at: chat.created_at,
    updated_at: chat.updated_at,
    parent_workflow: null,
    trigger: null,
    created_by: createdById ? { id: createdById, email: "" } : null,
    statusGroup,
    derivedStatus,
    statusLabel,
    statusPriority: metadata.priority,
    statusTone: metadata.tone,
    pendingApprovalCount,
    lastError,
    channelThread: null,
  }
}

/** How often a case's agent sessions list refreshes while it is on screen. */
export const CASE_AGENT_SESSIONS_POLL_MS = 10000

/** Agent sessions fetched per page in a case's agent sessions list. */
const CASE_AGENT_SESSIONS_PAGE_SIZE = 20

/** Result of {@link useCaseAgentSessions}. */
export interface UseCaseAgentSessionsResult {
  sessions: SessionListItem[]
  isLoading: boolean
  error: Error | null
  hasMore: boolean
  isLoadingMore: boolean
  loadMore: () => void
}

/**
 * Every agent session associated with one case, newest activity first.
 *
 * Polls only the first page, only while the
 * tab is visible, and stops once more pages are loaded.
 */
export function useCaseAgentSessions({
  caseId,
  workspaceId,
  enabled = true,
}: {
  caseId: string
  workspaceId: string
  enabled?: boolean
}): UseCaseAgentSessionsResult {
  const query = useInfiniteQuery<
    AgentSessionsSearchSessionsResponse,
    TracecatApiError,
    InfiniteData<AgentSessionsSearchSessionsResponse>,
    readonly unknown[],
    string | null
  >({
    queryKey: ["agent-sessions-search", workspaceId, "case-sessions", caseId],
    queryFn: ({ pageParam }) =>
      agentSessionsSearchSessions({
        workspaceId,
        limit: CASE_AGENT_SESSIONS_PAGE_SIZE,
        cursor: pageParam,
        caseId,
        orderBy: "updated_at",
        sort: "desc",
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) =>
      lastPage.has_more && lastPage.next_cursor ? lastPage.next_cursor : null,
    enabled: enabled && Boolean(workspaceId) && Boolean(caseId),
    retry: retryHandler,
    meta: { suppressErrorToast: true },
    refetchInterval: (query) => {
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        return false
      }
      const pageCount = query.state.data?.pages.length ?? 0
      return pageCount > 1 ? false : CASE_AGENT_SESSIONS_POLL_MS
    },
  })

  const sessions = useMemo(
    () =>
      query.data?.pages.flatMap((page) =>
        page.items.map(searchItemToSessionListItem)
      ) ?? [],
    [query.data]
  )

  return {
    sessions,
    isLoading: query.isLoading,
    error: query.error,
    hasMore: query.hasNextPage,
    isLoadingMore: query.isFetchingNextPage,
    loadMore: () => {
      void query.fetchNextPage()
    },
  }
}

/**
 * One flat, server-ordered list of sessions matching the page's filters.
 *
 * Every filter and the sort are applied by the API in its keyset selection,
 * so they are part of the query key: changing one restarts the cursor stream.
 * Polls only the first page, only while the tab is visible.
 */
export function useSessions({
  filters,
  orderBy,
  sort,
  enabled = true,
  autoRefresh = true,
  caseId = null,
  participating = false,
  initialSelectedId = null,
}: UseSessionsOptions): UseSessionsResult {
  const workspaceId = useWorkspaceId()
  const { user } = useAuth()
  const [selectedId, setSelectedId] = useState<string | null>(initialSelectedId)
  const [debouncedSearch] = useDebounce(filters.searchQuery, 300)
  const search = debouncedSearch.trim()

  // Pin relative cutoffs once per selection. Resolving them on every poll
  // would move the boundary forward each tick and drop rows just behind it.
  const updated = useMemo(
    () => resolveSessionDateFilter(filters.updatedAfter),
    [filters.updatedAfter]
  )
  const created = useMemo(
    () => resolveSessionDateFilter(filters.createdAfter),
    [filters.createdAfter]
  )
  const createdBy =
    filters.createdBy === "me" ? (user?.id ?? null) : filters.createdBy
  // The server reads the viewer from the session; the id keys the cache.
  const participantId = participating ? (user?.id ?? null) : null
  // Lists scoped to the viewer cannot run until the current user is known.
  const waitingForUser = (filters.createdBy === "me" || participating) && !user
  const statuses = useMemo(
    () => [...filters.statuses].sort(),
    [filters.statuses]
  )
  const entityType = filters.entityType === "all" ? null : filters.entityType

  const query = useInfiniteQuery<
    AgentSessionsSearchSessionsResponse,
    TracecatApiError,
    InfiniteData<AgentSessionsSearchSessionsResponse>,
    readonly unknown[],
    string | null
  >({
    queryKey: [
      "agent-sessions-search",
      workspaceId,
      "list",
      caseId,
      search,
      statuses,
      entityType,
      createdBy,
      participantId,
      filters.agentPresetId,
      updated,
      created,
      orderBy,
      sort,
    ],
    queryFn: ({ pageParam }) =>
      agentSessionsSearchSessions({
        workspaceId,
        limit: SESSIONS_PAGE_SIZE,
        cursor: pageParam,
        caseId,
        search: search || null,
        status: statuses.length > 0 ? statuses : null,
        entityType,
        createdBy,
        participating,
        agentPresetId: filters.agentPresetId,
        updatedAfter: updated.after,
        updatedBefore: updated.before,
        createdAfter: created.after,
        createdBefore: created.before,
        orderBy,
        sort,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) =>
      lastPage.has_more && lastPage.next_cursor ? lastPage.next_cursor : null,
    enabled: enabled && Boolean(workspaceId) && !waitingForUser,
    retry: retryHandler,
    refetchInterval: (state) => {
      if (!autoRefresh) {
        return false
      }
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        return false
      }
      // Pages loaded by "Show more" would each refetch on every tick.
      const pageCount = state.state.data?.pages.length ?? 0
      return pageCount > 1 ? false : SESSIONS_POLL_MS
    },
    // Keep rows stable for ordinary filter changes, but never show rows from a
    // different case while a case-scoped query is loading.
    placeholderData: (previousData, previousQuery) =>
      previousQuery?.queryKey[3] === caseId ? previousData : undefined,
  })

  const sessions = useMemo(
    () =>
      query.data?.pages.flatMap((page) =>
        page.items.map(searchItemToSessionListItem)
      ) ?? [],
    [query.data]
  )

  // A session opened from a link may be older than the pages loaded so far:
  // load more until it shows up, the list ends, or the limit is reached.
  const hasActiveFilters = Boolean(
    caseId ||
      search ||
      statuses.length > 0 ||
      entityType ||
      createdBy ||
      participating ||
      filters.agentPresetId ||
      updated.after ||
      updated.before ||
      created.after ||
      created.before
  )
  const pageCount = query.data?.pages.length ?? 0
  const selectedLoaded =
    selectedId !== null && sessions.some((session) => session.id === selectedId)
  const seekingLinked =
    selectedId !== null &&
    selectedId === initialSelectedId &&
    !selectedLoaded &&
    query.hasNextPage &&
    pageCount < LINKED_SESSION_MAX_PAGES
  // Beyond the page cap on an unfiltered list, resolve the linked session
  // directly by ID instead of silently dropping older deep links.
  const linkedBeyondCap =
    enabled &&
    !waitingForUser &&
    Boolean(workspaceId) &&
    selectedId !== null &&
    selectedId === initialSelectedId &&
    !selectedLoaded &&
    !query.isPlaceholderData &&
    !query.isLoading &&
    query.hasNextPage &&
    pageCount >= LINKED_SESSION_MAX_PAGES &&
    !hasActiveFilters

  const directLinkedQuery = useQuery<
    AgentSessionsGetSessionVercelResponse,
    TracecatApiError
  >({
    queryKey: ["chat", selectedId, workspaceId, "vercel"],
    queryFn: async () => {
      if (!selectedId) {
        throw new Error("No session ID available")
      }
      return await agentSessionsGetSessionVercel({
        sessionId: selectedId,
        workspaceId,
      })
    },
    enabled: linkedBeyondCap,
    retry: retryHandler,
    meta: { suppressErrorToast: true },
  })
  const directLinkedSession = useMemo(
    () =>
      linkedBeyondCap &&
      directLinkedQuery.data &&
      directLinkedQuery.data.id === selectedId
        ? vercelSessionToListItem(directLinkedQuery.data)
        : null,
    [linkedBeyondCap, directLinkedQuery.data, selectedId]
  )
  const resolvingDirectLinked =
    linkedBeyondCap &&
    (directLinkedQuery.isPending || directLinkedQuery.isFetching)

  const { fetchNextPage, isFetchingNextPage, isPlaceholderData } = query
  useEffect(() => {
    if (seekingLinked && !isFetchingNextPage && !isPlaceholderData) {
      void fetchNextPage()
    }
  }, [
    seekingLinked,
    isFetchingNextPage,
    isPlaceholderData,
    pageCount,
    fetchNextPage,
  ])

  // Drop a selection whose row left the list, so the side pane never shows a
  // session the filters hide.
  useEffect(() => {
    if (
      selectedId !== null &&
      !query.isPlaceholderData &&
      !query.isLoading &&
      !selectedLoaded &&
      !seekingLinked &&
      !resolvingDirectLinked &&
      !directLinkedSession
    ) {
      setSelectedId(null)
    }
  }, [
    selectedId,
    selectedLoaded,
    seekingLinked,
    resolvingDirectLinked,
    directLinkedSession,
    query.isPlaceholderData,
    query.isLoading,
  ])

  const selectedSession = useMemo(
    () =>
      sessions.find((session) => session.id === selectedId) ??
      directLinkedSession,
    [sessions, selectedId, directLinkedSession]
  )

  // A selection from another case must not keep its chat open while the new
  // cursor stream is loading.
  const selectionCaseId = useRef(caseId)
  useEffect(() => {
    if (selectionCaseId.current !== caseId) {
      selectionCaseId.current = caseId
      setSelectedId(null)
    }
  }, [caseId])

  return {
    sessions,
    selectedId,
    selectedSession,
    setSelectedId,
    isLoading: query.isLoading || waitingForUser,
    error: query.error ?? null,
    hasMore: query.hasNextPage,
    isLoadingMore: query.isFetchingNextPage,
    loadMore: () => {
      void query.fetchNextPage()
    },
  }
}

export function useDeleteApproval() {
  const workspaceId = useWorkspaceId()
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (sessionId: string) =>
      approvalsDeleteApproval({ sessionId, workspaceId }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["agent-sessions-search"] })
      // Keep the sidebar pending-approvals badge in sync immediately rather than
      // waiting for its independent poll/window-focus refetch.
      queryClient.invalidateQueries({
        queryKey: ["pending-approvals-count", workspaceId],
      })
    },
  })
}
