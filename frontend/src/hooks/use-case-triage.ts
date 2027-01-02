"use client"

import { useEffect, useRef } from "react"
import {
  type CaseRead,
  type CaseSeverity,
  type CaseTriageRead,
  type CaseTriageSettingsRead,
  type CaseTriageSettingsUpdate,
  type CaseVerdict,
  casesGetCase,
  caseTriageCreateCaseHypothesis,
  caseTriageGetCaseTriage,
  caseTriageGetCaseTriageEvalMetrics,
  caseTriageGetCaseTriageFunnel,
  caseTriageGetCaseTriageSettings,
  caseTriageGetCaseTriageToolCall,
  caseTriageListCaseTriageEvals,
  caseTriageListMitreAttack,
  caseTriageUpdateCaseTriageSettings,
  type HypothesisCreate,
  type HypothesisCreateRead,
  type MitreCatalogRead,
  type ToolCallDetailRead,
  type TriageEvalMetricsRead,
  type TriageEvalOutcome,
  type TriageEvalPage,
  type TriageFunnelRead,
  type TriageStatus,
} from "@/client"
import { invalidateCaseActivityQueries } from "@/lib/cases/invalidation"
import type { TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { isTriageActive } from "@/lib/triage"

/** How often an active triage run is re-read. */
export const TRIAGE_POLL_INTERVAL_MS = 3_000

/** A created-at window shared by the funnel and the evals queries. */
export interface TriageDateRange {
  start?: string | null
  end?: string | null
}

/** Query key of the workspace triage settings. */
export function caseTriageSettingsQueryKey(workspaceId: string) {
  return ["case-triage-settings", workspaceId] as const
}

/** Query key of one case's triage run. */
export function caseTriageQueryKey(workspaceId: string, caseId: string) {
  return ["case-triage", workspaceId, caseId] as const
}

/** The workspace's triage settings. */
export function useCaseTriageSettings(workspaceId: string, enabled = true) {
  const {
    data: triageSettings,
    isLoading: triageSettingsIsLoading,
    error: triageSettingsError,
  } = useQuery<CaseTriageSettingsRead, TracecatApiError>({
    queryKey: caseTriageSettingsQueryKey(workspaceId),
    queryFn: () => caseTriageGetCaseTriageSettings({ workspaceId }),
    enabled: enabled && Boolean(workspaceId),
    meta: { suppressErrorToast: true },
  })
  return { triageSettings, triageSettingsIsLoading, triageSettingsError }
}

/** Saves a partial change to the workspace's triage settings. */
export function useUpdateCaseTriageSettings(workspaceId: string) {
  const queryClient = useQueryClient()
  const { mutateAsync: updateTriageSettings, isPending: isUpdating } =
    useMutation<
      CaseTriageSettingsRead,
      TracecatApiError,
      CaseTriageSettingsUpdate
    >({
      mutationFn: (requestBody) =>
        caseTriageUpdateCaseTriageSettings({ workspaceId, requestBody }),
      onSuccess: (updated) => {
        queryClient.setQueryData(
          caseTriageSettingsQueryKey(workspaceId),
          updated
        )
        void queryClient.invalidateQueries({
          queryKey: ["case-triage-funnel", workspaceId],
        })
      },
      // The settings page reports each failure itself.
      meta: { suppressErrorToast: true },
    })
  return { updateTriageSettings, isUpdating }
}

/**
 * One case's triage run with its hypotheses. Polls while the run is queued or
 * working. `caseTriage` is `null` when the case was never triaged.
 */
export function useCaseTriage({
  workspaceId,
  caseId,
  enabled = true,
}: {
  workspaceId: string
  caseId: string
  enabled?: boolean
}) {
  const {
    data: caseTriage,
    isLoading: caseTriageIsLoading,
    error: caseTriageError,
  } = useQuery<CaseTriageRead | null, TracecatApiError>({
    queryKey: caseTriageQueryKey(workspaceId, caseId),
    queryFn: () => caseTriageGetCaseTriage({ workspaceId, caseId }),
    enabled: enabled && Boolean(workspaceId) && Boolean(caseId),
    refetchInterval: (query) =>
      isTriageActive(query.state.data?.status)
        ? TRIAGE_POLL_INTERVAL_MS
        : false,
    meta: { suppressErrorToast: true },
  })
  // A finished run may have written the case's verdict, tags or fields.
  const queryClient = useQueryClient()
  const status = caseTriage?.status
  const previousStatus = useRef(status)
  useEffect(() => {
    const wasActive = isTriageActive(previousStatus.current)
    previousStatus.current = status
    if (wasActive && status !== undefined && !isTriageActive(status)) {
      void invalidateCaseActivityQueries(queryClient, caseId, workspaceId)
    }
  }, [status, caseId, workspaceId, queryClient])
  return { caseTriage, caseTriageIsLoading, caseTriageError }
}

/**
 * Adds an analyst hypothesis to a case. The result's `triage_queued` says
 * whether that queued a triage run.
 */
export function useCreateCaseHypothesis({
  workspaceId,
  caseId,
}: {
  workspaceId: string
  caseId: string
}) {
  const queryClient = useQueryClient()
  const { mutateAsync: createHypothesis, isPending: isCreating } = useMutation<
    HypothesisCreateRead,
    TracecatApiError,
    HypothesisCreate
  >({
    mutationFn: (requestBody) =>
      caseTriageCreateCaseHypothesis({ workspaceId, caseId, requestBody }),
    onSuccess: async (created) => {
      if (created.triage_queued) {
        // The run is queued server-side; mark it so polling starts at once.
        queryClient.setQueryData<CaseTriageRead | null>(
          caseTriageQueryKey(workspaceId, caseId),
          (current) => (current ? { ...current, status: "pending" } : current)
        )
      }
      await queryClient.invalidateQueries({
        queryKey: caseTriageQueryKey(workspaceId, caseId),
      })
    },
  })
  return { createHypothesis, isCreating }
}

/**
 * One tool call with its stored arguments and result. Only read when an
 * analyst opens the raw call, so `enabled` follows that state.
 */
export function useCaseTriageToolCall({
  workspaceId,
  caseId,
  toolCallId,
  enabled,
}: {
  workspaceId: string
  caseId: string
  toolCallId: string
  enabled: boolean
}) {
  const {
    data: toolCall,
    isLoading: toolCallIsLoading,
    error: toolCallError,
  } = useQuery<ToolCallDetailRead, TracecatApiError>({
    queryKey: [
      ...caseTriageQueryKey(workspaceId, caseId),
      "tool-calls",
      toolCallId,
    ],
    queryFn: () =>
      caseTriageGetCaseTriageToolCall({ workspaceId, caseId, toolCallId }),
    enabled: enabled && Boolean(workspaceId && caseId && toolCallId),
    meta: { suppressErrorToast: true },
  })
  return { toolCall, toolCallIsLoading, toolCallError }
}

/** Counts for the triage funnel over a created-at window. */
export function useCaseTriageFunnel({
  workspaceId,
  range,
  enabled = true,
}: {
  workspaceId: string
  range?: TriageDateRange
  enabled?: boolean
}) {
  const start = range?.start ?? null
  const end = range?.end ?? null
  const {
    data: funnel,
    isLoading: funnelIsLoading,
    error: funnelError,
  } = useQuery<TriageFunnelRead, TracecatApiError>({
    queryKey: ["case-triage-funnel", workspaceId, start, end],
    queryFn: () => caseTriageGetCaseTriageFunnel({ workspaceId, start, end }),
    enabled: enabled && Boolean(workspaceId),
    meta: { suppressErrorToast: true },
  })
  return { funnel, funnelIsLoading, funnelError }
}

/** Agent verdict against the analyst's final verdict, over a window. */
export function useCaseTriageEvalMetrics({
  workspaceId,
  range,
}: {
  workspaceId: string
  range?: TriageDateRange
}) {
  const start = range?.start ?? null
  const end = range?.end ?? null
  const {
    data: metrics,
    isLoading: metricsIsLoading,
    error: metricsError,
  } = useQuery<TriageEvalMetricsRead, TracecatApiError>({
    queryKey: ["case-triage-eval-metrics", workspaceId, start, end],
    queryFn: () =>
      caseTriageGetCaseTriageEvalMetrics({ workspaceId, start, end }),
    enabled: Boolean(workspaceId),
    meta: { suppressErrorToast: true },
  })
  return { metrics, metricsIsLoading, metricsError }
}

/** The evals table's filters. An empty list or null matches every case. */
export interface TriageEvalFilters {
  /** Matches the case title or short ID. */
  search: string
  /** The verdict triage saved, not the agent's own pick. */
  triageVerdict: CaseVerdict[]
  needsReview: boolean | null
  finalVerdict: CaseVerdict[]
  outcome: TriageEvalOutcome[]
  severity: CaseSeverity[]
  triageStatus: TriageStatus[]
  autoClosed: boolean | null
}

/** One page of triaged cases for the evals table. */
export function useCaseTriageEvals({
  workspaceId,
  range,
  filters,
  limit,
  cursor,
}: {
  workspaceId: string
  range?: TriageDateRange
  filters: TriageEvalFilters
  limit: number
  cursor: string | null
}) {
  const start = range?.start ?? null
  const end = range?.end ?? null
  const search = filters.search.trim()
  const {
    data: evalsPage,
    isLoading: evalsIsLoading,
    isFetching: evalsIsFetching,
    error: evalsError,
  } = useQuery<TriageEvalPage, TracecatApiError>({
    queryKey: [
      "case-triage-evals",
      workspaceId,
      start,
      end,
      { ...filters, search },
      limit,
      cursor,
    ],
    queryFn: () =>
      caseTriageListCaseTriageEvals({
        workspaceId,
        start,
        end,
        limit,
        cursor,
        search: search || null,
        triageVerdict: filters.triageVerdict,
        needsReview: filters.needsReview,
        finalVerdict: filters.finalVerdict,
        outcome: filters.outcome,
        severity: filters.severity,
        triageStatus: filters.triageStatus,
        autoClosed: filters.autoClosed,
      }),
    enabled: Boolean(workspaceId),
    placeholderData: (previous) => previous,
    meta: { suppressErrorToast: true },
  })
  return { evalsPage, evalsIsLoading, evalsIsFetching, evalsError }
}

/** The MITRE ATT&CK tactics and parent techniques bundled with the server. */
export function useMitreCatalog(workspaceId: string, enabled = true) {
  const {
    data: mitreCatalog,
    isLoading: mitreCatalogIsLoading,
    error: mitreCatalogError,
  } = useQuery<MitreCatalogRead, TracecatApiError>({
    queryKey: ["mitre-attack", workspaceId],
    queryFn: () => caseTriageListMitreAttack({ workspaceId }),
    enabled: enabled && Boolean(workspaceId),
    staleTime: Number.POSITIVE_INFINITY,
    meta: { suppressErrorToast: true },
  })
  return { mitreCatalog, mitreCatalogIsLoading, mitreCatalogError }
}

/** A case another case's triage run acted on, for its short ID and title. */
export function useTriageTargetCase({
  workspaceId,
  caseId,
  enabled,
}: {
  workspaceId: string
  caseId: string
  enabled: boolean
}) {
  const { data: targetCase } = useQuery<CaseRead, TracecatApiError>({
    queryKey: ["case-triage-target", workspaceId, caseId],
    queryFn: () => casesGetCase({ workspaceId, caseId }),
    enabled,
    retry: false,
    meta: { suppressErrorToast: true },
  })
  return { targetCase }
}
