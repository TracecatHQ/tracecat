"use client"

import type { ContentPackRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ReadinessParts } from "@/components/onboarding/builtin-resource-rows"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import {
  type BuiltinReadiness,
  type BuiltinReadinessType,
  builtinReadinessFor,
} from "@/components/onboarding/setup-tracecat-model"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { useContentPack } from "@/hooks/use-content-pack"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Readiness of a built-in row on the Agents, Skills or Workflows page, read
 * from the same content pack status as the Library page. The connect
 * action opens Getting started at the missing connection. Renders nothing for
 * other resources, detached copies, and multi-tenant deployments.
 */
export function BuiltinReadinessBadge({
  resourceType,
  id,
}: {
  resourceType: BuiltinReadinessType
  id: string
}) {
  const workspaceId = useWorkspaceId()
  const ossSetupEnabled = useBuiltinContentPackEnabled()
  const { contentPack } = useContentPack(workspaceId, {
    enabled: ossSetupEnabled,
  })
  if (!ossSetupEnabled) return null
  return (
    <BuiltinReadinessBadgeForPack
      resourceType={resourceType}
      id={id}
      contentPack={contentPack}
    />
  )
}

/** Render a readiness badge using a content-pack result fetched by the parent. */
export function BuiltinReadinessBadgeForPack({
  resourceType,
  id,
  contentPack,
}: {
  resourceType: BuiltinReadinessType
  id: string
  contentPack: ContentPackRead | undefined
}) {
  // Same scopes as the Library page's Connect action.
  const canCreateSecrets = useScopeCheck("secret:create")
  const canUpdateSecrets = useScopeCheck("secret:update")
  const canCreateVariables = useScopeCheck("variable:create")
  const canUpdateVariables = useScopeCheck("variable:update")
  const canConnect =
    canCreateSecrets === true &&
    canUpdateSecrets === true &&
    canCreateVariables === true &&
    canUpdateVariables === true
  const readiness = builtinReadinessFor(
    contentPack,
    resourceType,
    id,
    canConnect
  )
  if (!readiness) return null
  return <ReadinessBadgeContent readiness={readiness} />
}

function ReadinessBadgeContent({ readiness }: { readiness: BuiltinReadiness }) {
  const { open } = useSetupTracecat()
  // These pages show no vendor chip, so a bare "Connect" names the vendor.
  const connect =
    readiness.connect?.label === "Connect"
      ? {
          ...readiness.connect,
          label: `Connect ${readiness.connect.connectionName}`,
        }
      : readiness.connect
  return (
    <span className="flex shrink-0 items-center gap-1.5">
      <ReadinessParts
        readiness={{ ...readiness, connect }}
        onConnect={(connectionId) => open("tools", connectionId)}
      />
    </span>
  )
}
