const DEFAULT_ORGANIZATION_ID_KEY = "default_organization_id"
const DEFAULT_WORKSPACES_KEY = "default_workspaces"

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

/** Return the user's pinned default organization ID, if set. */
export function getDefaultOrganizationId(
  settings?: Record<string, unknown>
): string | null {
  if (!isRecord(settings)) {
    return null
  }
  const value = settings[DEFAULT_ORGANIZATION_ID_KEY]
  return typeof value === "string" && value.length > 0 ? value : null
}

/** Return the user's pinned default workspace ID for a given organization. */
export function getDefaultWorkspaceId(
  settings: Record<string, unknown> | undefined,
  organizationId: string | undefined
): string | null {
  if (!organizationId || !isRecord(settings)) {
    return null
  }
  const map = settings[DEFAULT_WORKSPACES_KEY]
  if (!isRecord(map)) {
    return null
  }
  const value = map[organizationId]
  return typeof value === "string" && value.length > 0 ? value : null
}

/** Return true when the user has pinned a default workspace in at least one org. */
export function hasAnyDefaultWorkspace(
  settings?: Record<string, unknown>
): boolean {
  if (!isRecord(settings)) {
    return false
  }
  const map = settings[DEFAULT_WORKSPACES_KEY]
  if (!isRecord(map)) {
    return false
  }
  return Object.values(map).some(
    (value) => typeof value === "string" && value.length > 0
  )
}

/** Build a partial `user.settings` patch to pin or unpin the default organization. */
export function buildDefaultOrganizationPatch(
  organizationId: string | null
): Record<string, unknown> {
  return { [DEFAULT_ORGANIZATION_ID_KEY]: organizationId }
}

/** Build a partial `user.settings` patch to pin or unpin an organization's default workspace. */
export function buildDefaultWorkspacePatch(
  organizationId: string,
  workspaceId: string | null
): Record<string, unknown> {
  return {
    [DEFAULT_WORKSPACES_KEY]: {
      [organizationId]: workspaceId,
    },
  }
}
