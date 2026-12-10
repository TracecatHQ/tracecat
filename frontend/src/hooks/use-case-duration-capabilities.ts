"use client"

import { getCaseDurationCapabilities } from "@/lib/case-durations"
import { caseDurationCapabilitiesQueryKey } from "@/lib/cases/invalidation"
import { useQuery } from "@/lib/query"

/** What duration definitions the workspace can store, and whether that is known. */
export interface CaseDurationCapabilityState {
  /**
   * Whether definitions can use field changes yet: not until the upgrade
   * finishes moving existing durations, about a day after upgrading. False
   * while loading or if the check fails, so the builder only offers what
   * every API version accepts.
   */
  changeAnchors: boolean
  /** Whether the check has finished, successfully or not. */
  isLoaded: boolean
}

/**
 * Whether duration definitions can use field changes yet. Fetches nothing
 * while `enabled` is false or there is no workspace ID.
 */
export function useCaseDurationCapabilities(
  workspaceId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
): CaseDurationCapabilityState {
  const { data, isSuccess, isError } = useQuery({
    queryKey: caseDurationCapabilitiesQueryKey(workspaceId ?? ""),
    queryFn: async () => await getCaseDurationCapabilities(workspaceId ?? ""),
    enabled: enabled && Boolean(workspaceId),
  })
  return {
    changeAnchors: data?.change_anchors ?? false,
    isLoaded: isSuccess || isError,
  }
}
