"use client"

import { RefreshCwIcon } from "lucide-react"
import { PlatformRegistryReposTable } from "@/components/admin/platform-registry-repos-table"
import { PlatformRegistryStatus } from "@/components/admin/platform-registry-status"
import { SettingsPage } from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { toast } from "@/components/ui/use-toast"
import { useAdminRegistryStatus, useAdminRegistrySync } from "@/hooks/use-admin"

export default function AdminRegistryPage() {
  const { status, isLoading, refetch } = useAdminRegistryStatus()
  const { syncAllRepositories, syncAllPending } = useAdminRegistrySync()

  const handleSyncAll = async () => {
    try {
      await syncAllRepositories(false)
      toast({
        title: "Sync complete",
        description: "All repositories have been synced successfully.",
      })
      refetch()
    } catch (error) {
      console.error("Failed to sync repositories", error)
      toast({
        title: "Sync failed",
        description: "Failed to sync repositories. Please try again.",
        variant: "destructive",
      })
    }
  }

  return (
    <SettingsPage
      title="Repositories"
      description="Platform registry repositories and their sync status."
      width="wide"
      actions={
        <Button size="sm" onClick={handleSyncAll} disabled={syncAllPending}>
          <RefreshCwIcon
            className={`mr-2 size-4 ${syncAllPending ? "animate-spin" : ""}`}
          />
          {syncAllPending ? "Syncing..." : "Sync all"}
        </Button>
      }
    >
      <PlatformRegistryStatus status={status} isLoading={isLoading} />
      <PlatformRegistryReposTable />
    </SettingsPage>
  )
}
