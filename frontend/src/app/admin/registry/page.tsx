"use client"

import { RefreshCwIcon } from "lucide-react"
import { PlatformRegistryReposTable } from "@/components/admin/platform-registry-repos-table"
import { PlatformRegistryStatus } from "@/components/admin/platform-registry-status"
import { TablePage } from "@/components/page-toolbar"
import { Button } from "@/components/ui/button"
import { toast } from "@/components/ui/use-toast"
import { useAdminRegistryStatus, useAdminRegistrySync } from "@/hooks/use-admin"
import { cn } from "@/lib/utils"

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
    <TablePage>
      <PlatformRegistryReposTable
        actions={
          <>
            <PlatformRegistryStatus status={status} isLoading={isLoading} />
            <Button
              variant="outline"
              size="sm"
              className="h-7 bg-background text-xs"
              onClick={handleSyncAll}
              disabled={syncAllPending}
            >
              <RefreshCwIcon
                className={cn(
                  "mr-1 size-3.5",
                  syncAllPending && "animate-spin"
                )}
              />
              {syncAllPending ? "Syncing..." : "Sync all"}
            </Button>
          </>
        }
      />
    </TablePage>
  )
}
