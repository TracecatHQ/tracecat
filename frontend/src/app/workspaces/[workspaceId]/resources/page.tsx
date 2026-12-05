"use client"

import { BuiltinResourcesPage } from "@/components/onboarding/builtin-resources-page"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function WorkspaceResourcesPage() {
  const workspaceId = useWorkspaceId()
  return <BuiltinResourcesPage workspaceId={workspaceId} />
}
