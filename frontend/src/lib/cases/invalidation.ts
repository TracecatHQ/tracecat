import type { QueryClient } from "@/lib/query"

/** Query key for a case's computed durations. */
export function caseDurationsQueryKey(caseId: string, workspaceId: string) {
  return ["case-durations", caseId, workspaceId] as const
}

/** Refetch a case's durations after a change that can start or end one. */
export function invalidateCaseDurationQueries(
  queryClient: QueryClient,
  caseId: string,
  workspaceId: string
) {
  queryClient.invalidateQueries({
    queryKey: caseDurationsQueryKey(caseId, workspaceId),
  })
}

/** Invalidate field metadata and case data after a field definition changes. */
export async function invalidateCaseFieldQueries(
  queryClient: QueryClient,
  workspaceId: string
): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({
      queryKey: ["case-fields", workspaceId],
    }),
    queryClient.invalidateQueries({ queryKey: ["case"] }),
    queryClient.invalidateQueries({ queryKey: ["cases"] }),
  ])
}

/**
 * Invalidate the common set of case queries that should refresh
 * after any case-mutating action (events, durations, case detail).
 *
 * Individual hooks should still invalidate their domain-specific keys
 * (e.g., "case-tasks", "case-tags") in addition to calling this.
 */
export function invalidateCaseActivityQueries(
  queryClient: QueryClient,
  caseId: string,
  workspaceId: string
) {
  queryClient.invalidateQueries({ queryKey: ["case", caseId] })
  queryClient.invalidateQueries({
    queryKey: ["case-events", caseId, workspaceId],
  })
  invalidateCaseDurationQueries(queryClient, caseId, workspaceId)
}

/**
 * Refetch every view that shows parent/sub-case relationships, and every
 * case's durations, which a sub-case or parent change can start or end.
 */
export async function invalidateCaseHierarchy(
  queryClient: QueryClient
): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ["cases"] }),
    queryClient.invalidateQueries({ queryKey: ["case"] }),
    queryClient.invalidateQueries({ queryKey: ["case-events"] }),
    queryClient.invalidateQueries({ queryKey: ["case-durations"] }),
  ])
}
