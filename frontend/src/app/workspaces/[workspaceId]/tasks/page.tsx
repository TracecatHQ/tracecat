"use client"

import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { TaskActionsDashboard } from "@/components/task-actions/task-actions-dashboard"

export default function WorkspaceTaskActionsPage() {
  const canReadCases = useScopeCheck("case:read")

  if (canReadCases === undefined) {
    return <CenteredSpinner />
  }

  if (!canReadCases) {
    return null
  }

  return (
    <div className="size-full overflow-auto">
      <div className="flex h-full flex-col">
        <TaskActionsDashboard />
      </div>
    </div>
  )
}
