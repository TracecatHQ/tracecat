import type { CaseUpdate } from "@/client"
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

/** Query key for a case's durations read after one version of the case. */
export function caseDurationsVersionQueryKey(
  caseId: string,
  workspaceId: string,
  caseVersion: number
) {
  return [...caseDurationsQueryKey(caseId, workspaceId), caseVersion] as const
}

/** The case version in a `caseDurationsVersionQueryKey`, if it is one. */
export function caseDurationsKeyVersion(
  queryKey: readonly unknown[]
): number | undefined {
  const version = queryKey[caseDurationsQueryKey("", "").length]
  return typeof version === "number" ? version : undefined
}

/** Query key for what duration definitions a workspace can store. */
export function caseDurationCapabilitiesQueryKey(workspaceId: string) {
  return ["case-duration-capabilities", workspaceId] as const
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
export async function invalidateCaseActivityQueries(
  queryClient: QueryClient,
  caseId: string,
  workspaceId: string
): Promise<void> {
  // Reading a case records a case_viewed event, so read events after it.
  await queryClient.invalidateQueries({ queryKey: ["case", caseId] })
  await queryClient.invalidateQueries({
    queryKey: ["case-events", caseId, workspaceId],
  })
}

/**
 * Refetch the case list and every open case with its events, after a change
 * to many cases at once or to parent/sub-case links. An open case's durations
 * follow its refetch.
 */
export async function invalidateCaseListAndDetails(
  queryClient: QueryClient
): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ["cases"] }),
    invalidateOpenCaseActivity(queryClient),
  ])
}

/**
 * Refetch what a change to one case touched: the case list, and the case with
 * its events and durations. Closing or resolving a case can also close its
 * sub-cases on the server, so then every open case is refetched instead.
 */
export async function invalidateAfterCaseUpdate(
  queryClient: QueryClient,
  caseId: string,
  workspaceId: string,
  update: Pick<CaseUpdate, "status">
): Promise<void> {
  // The triage run says whether and when a person decided the case.
  void queryClient.invalidateQueries({
    queryKey: ["case-triage", workspaceId, caseId],
  })
  if (update.status === "closed" || update.status === "resolved") {
    await invalidateCaseListAndDetails(queryClient)
    return
  }
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ["cases"] }),
    invalidateCaseActivityQueries(queryClient, caseId, workspaceId),
  ])
}

/**
 * Refetch every open case and its events, without the case list: after a
 * change made away from the case itself, such as a response action run,
 * whose events the open case's activity and durations should pick up.
 */
export async function invalidateOpenCaseActivity(
  queryClient: QueryClient
): Promise<void> {
  // Reading a case records a case_viewed event, so read events after it.
  await queryClient.invalidateQueries({ queryKey: ["case"] })
  await queryClient.invalidateQueries({ queryKey: ["case-events"] })
}
