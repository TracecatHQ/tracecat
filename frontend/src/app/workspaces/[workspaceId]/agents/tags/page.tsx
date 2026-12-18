"use client"

import { AgentTagsView } from "@/components/agents/agent-tags-view"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function AgentTagsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const agentAddonsEnabled = hasEntitlement("agent_addons")

  if (isLoading) return <CenteredSpinner />

  if (!agentAddonsEnabled) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full max-w-[1000px] items-center justify-center py-8">
          <EntitlementRequiredEmptyState description="Agent tags are unavailable on your current plan." />
        </div>
      </div>
    )
  }

  return <AgentTagsView />
}
