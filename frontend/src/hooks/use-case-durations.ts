"use client"

import type { CaseDurationRead } from "@/client"
import { listCaseDurations } from "@/lib/case-durations"
import {
  caseDurationsKeyVersion,
  caseDurationsQueryKey,
  caseDurationsVersionQueryKey,
} from "@/lib/cases/invalidation"
import type { TracecatApiError } from "@/lib/errors"
import { type QueryClient, useQuery, useQueryClient } from "@/lib/query"

/** The durations last read for a case, from any version of it in the cache. */
function latestCaseDurations(
  queryClient: QueryClient,
  caseId: string,
  workspaceId: string
): CaseDurationRead[] | undefined {
  let latest: { version: number; data: CaseDurationRead[] } | undefined
  for (const [key, data] of queryClient.getQueriesData<CaseDurationRead[]>({
    queryKey: caseDurationsQueryKey(caseId, workspaceId),
  })) {
    const version = caseDurationsKeyVersion(key)
    if (
      data !== undefined &&
      version !== undefined &&
      (latest === undefined || version > latest.version)
    ) {
      latest = { version, data }
    }
  }
  return latest?.data
}

/**
 * A case's computed durations, read after a given fetch of the case.
 *
 * `caseVersion` is the case query's `dataUpdatedAt` and part of the query
 * key, so every completed case fetch starts its own read. A read still in
 * flight for an older version lands under that version, never this one.
 * Each version starts from the case's latest durations, so they stay on
 * screen while it loads, and a failed read keeps them without an error toast.
 * They are seeded from the cache with `initialData`, not `placeholderData`,
 * so a panel that mounts again also starts from them.
 */
export function useCaseDurations({
  caseId,
  workspaceId,
  caseVersion,
  enabled = true,
}: {
  caseId: string
  workspaceId: string
  caseVersion: number
  enabled: boolean
}) {
  const queryClient = useQueryClient()
  const {
    data: caseDurations,
    isLoading: caseDurationsIsLoading,
    error: caseDurationsError,
  } = useQuery<CaseDurationRead[], TracecatApiError>({
    queryKey: caseDurationsVersionQueryKey(caseId, workspaceId, caseVersion),
    queryFn: async () => await listCaseDurations(workspaceId, caseId),
    enabled: Boolean(caseId && workspaceId) && caseVersion > 0 && enabled,
    initialData: () => latestCaseDurations(queryClient, caseId, workspaceId),
    // Seeded durations are from an older version: read this one anyway.
    initialDataUpdatedAt: 0,
    // Older versions are only needed to seed the next one.
    gcTime: 60_000,
    // A focus refetch also refetches the case, which starts a new version.
    refetchOnWindowFocus: false,
  })

  return {
    caseDurations,
    caseDurationsIsLoading,
    caseDurationsError,
  }
}
