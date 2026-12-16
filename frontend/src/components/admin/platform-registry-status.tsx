"use client"

import type { AdminRegistryGetRegistryStatusResponse } from "@/client"
import { getRelativeTime } from "@/lib/event-history"

type PlatformRegistryStatusProps = {
  status?: AdminRegistryGetRegistryStatusResponse
  isLoading: boolean
}

/** Muted toolbar summary of the platform registry: repository count and last sync. */
export function PlatformRegistryStatus({
  status,
  isLoading,
}: PlatformRegistryStatusProps) {
  if (isLoading) {
    return null
  }
  const total = status?.total_repositories ?? 0
  const lastSync = status?.last_sync_at
    ? getRelativeTime(new Date(status.last_sync_at))
    : "never"

  return (
    <span className="whitespace-nowrap text-xs text-muted-foreground">
      {total} {total === 1 ? "repository" : "repositories"} · Last sync{" "}
      {lastSync}
    </span>
  )
}
