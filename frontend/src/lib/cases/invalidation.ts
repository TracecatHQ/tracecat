import type { QueryClient } from "@/lib/query"

/**
 * Query key for a case's computed durations.
 *
 * Durations are computed from case events, and the case panel refetches them
 * after every fetch of the case (`case-panel-view.tsx`). To refresh them after
 * a change, invalidate the case, as `invalidateCaseActivityQueries` does.
 */
export function caseDurationsQueryKey(caseId: string, workspaceId: string) {
  return ["case-durations", caseId, workspaceId] as const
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
 * after any case-mutating action (events and case detail; durations follow
 * the case detail refetch).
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
}

/**
 * Refetch the case list and every open case with its events, after a change
 * to many cases at once. An open case's durations follow its refetch.
 */
export async function invalidateCaseListAndDetails(
  queryClient: QueryClient
): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ["cases"] }),
    queryClient.invalidateQueries({ queryKey: ["case"] }),
    queryClient.invalidateQueries({ queryKey: ["case-events"] }),
  ])
}

/** Refetch every view that shows parent/sub-case relationships. */
export async function invalidateCaseHierarchy(
  queryClient: QueryClient
): Promise<void> {
  await invalidateCaseListAndDetails(queryClient)
}
