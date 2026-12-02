"use client"

import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { ResponseActionsDashboard } from "@/components/response-actions/response-actions-dashboard"

export default function WorkspaceResponseActionsPage() {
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
        <ResponseActionsDashboard />
      </div>
    </div>
  )
}
