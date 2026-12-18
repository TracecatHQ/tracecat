"use client"

import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { SkillTagsView } from "@/components/skills/skill-tags-view"
import { useEntitlements } from "@/hooks/use-entitlements"

export default function SkillTagsPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const agentAddonsEnabled = hasEntitlement("agent_addons")

  if (isLoading) return <CenteredSpinner />

  if (!agentAddonsEnabled) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full max-w-[1000px] items-center justify-center py-8">
          <EntitlementRequiredEmptyState description="Skill tags are unavailable on your current plan." />
        </div>
      </div>
    )
  }

  return <SkillTagsView />
}
