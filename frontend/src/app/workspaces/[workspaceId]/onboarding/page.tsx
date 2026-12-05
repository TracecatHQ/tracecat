"use client"

import { BuiltinBundleOnboarding } from "@/components/onboarding/builtin-bundle-onboarding"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function WorkspaceOnboardingPage() {
  const workspaceId = useWorkspaceId()
  return (
    <div className="size-full overflow-auto">
      <BuiltinBundleOnboarding workspaceId={workspaceId} />
    </div>
  )
}
