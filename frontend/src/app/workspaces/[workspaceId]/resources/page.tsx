"use client"

import { notFound } from "next/navigation"
import { CenteredSpinner } from "@/components/loading/spinner"
import { BuiltinResourcesPage } from "@/components/onboarding/builtin-resources-page"
import { useBuiltinContentPackStatus } from "@/hooks/use-builtin-content-pack-enabled"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function WorkspaceResourcesPage() {
  const workspaceId = useWorkspaceId()
  const { enabled, isLoading } = useBuiltinContentPackStatus()
  if (isLoading) return <CenteredSpinner />
  // Built-in resources only exist with the builtin-content-pack flag on.
  if (!enabled) notFound()
  return <BuiltinResourcesPage workspaceId={workspaceId} />
}
