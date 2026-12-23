"use client"

import { Table2Icon } from "lucide-react"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { useListTables } from "@/lib/hooks"

function TablesEmptyState({ workspaceId }: { workspaceId: string }) {
  const { tables, tablesIsLoading, tablesError } = useListTables({
    workspaceId,
  })

  if (tablesIsLoading) {
    return <CenteredSpinner />
  }
  if (tablesError) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full flex-col space-y-12 py-8">
          <AlertNotification
            level="error"
            message={tablesError.message || "Error loading tables."}
          />
        </div>
      </div>
    )
  }

  const hasTables = (tables?.length ?? 0) > 0

  return (
    <div className="flex size-full flex-col overflow-auto">
      <ListEmptyState
        icon={Table2Icon}
        title={hasTables ? "Select a table" : "No tables yet"}
        description={
          hasTables
            ? "Choose a table from the sidebar to view its rows and schema."
            : "Create a table to store lookup data for workflows."
        }
      />
    </div>
  )
}

export default function TablesPage() {
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()

  if (workspaceLoading) {
    return <CenteredSpinner />
  }
  if (workspaceError) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full flex-col space-y-12 py-8">
          <AlertNotification
            level="error"
            message="Error loading workspace info."
          />
        </div>
      </div>
    )
  }
  if (!workspace) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full flex-col space-y-12 py-8">
          <AlertNotification level="error" message="Workspace not found." />
        </div>
      </div>
    )
  }

  return <TablesEmptyState workspaceId={workspace.id} />
}
