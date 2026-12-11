import type { ScopeRead } from "@/client"
import { capitalizeFirst } from "@/lib/utils"

// Permission levels for resource categories
export type PermissionLevel =
  | "none"
  | "read"
  | "write"
  | "execute"
  | "admin"
  | "mixed"

/** A level the menus can set; "mixed" is only ever read back. */
export type AssignableLevel = Exclude<PermissionLevel, "mixed">

export const ASSIGNABLE_LEVELS: AssignableLevel[] = [
  "none",
  "read",
  "write",
  "execute",
  "admin",
]

// Actions included at each permission level (cumulative)
export const LEVEL_ACTIONS: Record<AssignableLevel, string[]> = {
  none: [],
  read: ["read"],
  // Git sync mirrors the presets: editors push, admins also pull.
  write: ["read", "create", "update", "push"],
  // `submit` is how a form is executed: `form:submit`.
  execute: ["read", "execute", "submit"],
  admin: [
    "read",
    "create",
    "update",
    "delete",
    "invite",
    "remove",
    "manage",
    "execute",
    "push",
    "pull",
    "submit",
    "terminate",
    "disable",
    // `notification:broadcast` messages every workspace member.
    "broadcast",
  ],
}

/** Metadata for a group of related RBAC resources. */
export interface ResourceCategory {
  label: string
  description: string
  resources: string[]
}

// Resource category definitions with display names
export const RESOURCE_CATEGORIES = {
  workflows: {
    label: "Workflows",
    description: "Workflow automation and execution",
    resources: ["workflow", "schedule", "trigger"],
  },
  forms: {
    label: "Forms",
    description: "Forms, submitting them, and their submissions",
    resources: ["form"],
  },
  cases: {
    label: "Cases",
    description: "Case management and tracking",
    resources: ["case"],
  },
  data: {
    label: "Data",
    description: "Tables, tags, and variables",
    resources: ["table", "tag", "variable"],
  },
  agents: {
    label: "Agents",
    description: "AI agent configuration and execution",
    resources: ["agent"],
  },
  secrets: {
    label: "Secrets",
    description: "Credential, secret, and network tunnel management",
    resources: ["secret", "tunnel"],
  },
  integrations: {
    label: "Integrations",
    description: "OAuth and MCP integration management",
    resources: ["integration"],
  },
  gitSync: {
    label: "Git sync",
    description: "Push workspace resources to Git and pull them back",
    resources: ["workspace_sync"],
  },
  workspace: {
    label: "Workspace",
    description: "Workspace settings, members, and access control",
    resources: [
      "workspace",
      "workspace:member",
      "workspace:rbac",
      "notification",
    ],
  },
  organization: {
    label: "Organization",
    description: "Organization settings, members, and RBAC",
    resources: ["org"],
  },
  actions: {
    label: "Actions",
    description: "Registry action execution permissions",
    resources: ["action"],
  },
} satisfies Record<string, ResourceCategory>

/** Valid category keys in {@link RESOURCE_CATEGORIES}. */
export type ResourceCategoryKey = keyof typeof RESOURCE_CATEGORIES

/** Whether `key` is a known {@link ResourceCategoryKey}. */
export function isResourceCategoryKey(key: string): key is ResourceCategoryKey {
  return Object.hasOwn(RESOURCE_CATEGORIES, key)
}

/** Typed `[key, category]` entries for {@link RESOURCE_CATEGORIES}. */
export function getResourceCategoryEntries(): Array<
  [ResourceCategoryKey, ResourceCategory]
> {
  const entries: Array<[ResourceCategoryKey, ResourceCategory]> = []
  for (const key of Object.keys(RESOURCE_CATEGORIES)) {
    if (isResourceCategoryKey(key)) {
      entries.push([key, RESOURCE_CATEGORIES[key]])
    }
  }
  return entries
}

// Display labels for permission levels
export const LEVEL_LABELS: Record<PermissionLevel, string> = {
  none: "None",
  read: "Read",
  write: "Write",
  execute: "Execute",
  admin: "Admin",
  mixed: "Custom",
}

const EXECUTE_ONLY_ACTIONS = LEVEL_ACTIONS.execute.filter(
  (action) => action !== "read"
)

/**
 * Levels offered in a category's menu. Execute appears only where an execute
 * scope exists; Write stays visible on Organization only when set.
 */
export function getAvailableLevels(
  categoryKey: string,
  categoryScopes: ScopeRead[],
  currentLevel: PermissionLevel
): AssignableLevel[] {
  const levels: AssignableLevel[] = ["none", "read"]
  if (categoryKey !== "organization" || currentLevel === "write") {
    levels.push("write")
  }
  if (
    categoryScopes.some((scope) =>
      EXECUTE_ONLY_ACTIONS.includes(scope.action.split(":")[0])
    )
  ) {
    levels.push("execute")
  }
  levels.push("admin")
  return levels
}

const MAX_SUMMARY_NAMES = 3

/** The first few names, with an ellipsis when more are hidden. */
export function summarizeNames(names: string[]): string {
  const shown = names.slice(0, MAX_SUMMARY_NAMES).join(", ")
  return names.length > MAX_SUMMARY_NAMES ? `${shown} …` : shown
}

const MAX_DESCRIBED_ACTIONS = 4

/** Describe what a level grants in a category, e.g. "Read, create and update". */
export function describePermissionLevel(
  categoryResources: string[],
  scopes: ScopeRead[],
  level: AssignableLevel
): string {
  if (level === "none") return "No access"
  const scopeIds = new Set(getScopesForLevel(categoryResources, scopes, level))
  const actions: string[] = []
  for (const scope of scopes) {
    if (!scopeIds.has(scope.id)) continue
    const action = scope.action.split(":")[0]
    if (!actions.includes(action)) actions.push(action)
  }
  if (actions.length === 0) return "No scopes available"
  if (actions.length === 1 && actions[0] === "read") return "View only"
  // Admin lists every action in a stable order: read, create, update, ...
  const order = LEVEL_ACTIONS.admin
  const rank = (action: string) => {
    const index = order.indexOf(action)
    return index === -1 ? order.length : index
  }
  actions.sort((a, b) => rank(a) - rank(b))
  const shown = actions.slice(0, MAX_DESCRIBED_ACTIONS)
  const hidden = actions.length - shown.length
  const words = shown.map((action, index) =>
    index === 0 ? capitalizeFirst(action) : action
  )
  if (hidden > 0) return `${words.join(", ")} and ${hidden} more`
  if (words.length === 1) return words[0]
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`
}

/** Seeded wildcard that grants every registry action, including future ones. */
export const ALL_ACTIONS_SCOPE_NAME = "action:*:execute"

export type ActionAccessMode = "none" | "all" | "selected"

/** Whether a selection grants no actions, all actions, or a chosen set. */
export function getActionAccessMode(
  actionScopes: ScopeRead[],
  selectedScopeIds: Set<string>
): ActionAccessMode {
  const selected = actionScopes.filter((s) => selectedScopeIds.has(s.id))
  if (selected.length === 0) return "none"
  if (selected.some((s) => s.name === ALL_ACTIONS_SCOPE_NAME)) return "all"
  const hasWildcard = actionScopes.some(
    (s) => s.name === ALL_ACTIONS_SCOPE_NAME
  )
  if (!hasWildcard && selected.length === actionScopes.length) return "all"
  return "selected"
}

/** Scope ids that grant every action: the wildcard when seeded, else every row. */
export function getAllActionsScopeIds(actionScopes: ScopeRead[]): string[] {
  const wildcard = actionScopes.find((s) => s.name === ALL_ACTIONS_SCOPE_NAME)
  return wildcard ? [wildcard.id] : actionScopes.map((s) => s.id)
}

const WILDCARD_ACTION_SCOPE = /^action:(.+\*):execute$/

/** The registry key an action scope grants, e.g. `tools.okta.list_users` or `core.*`. */
export function getActionScopeKey(scope: ScopeRead): string | null {
  if (!isActionScopeResource(scope.resource)) return null
  // Seeded wildcards like `action:core.*:execute` carry only a prefix resource.
  const wildcard = WILDCARD_ACTION_SCOPE.exec(scope.name)
  if (wildcard) return wildcard[1]
  return getActionScopeTarget(scope)
}

/** The integration an action belongs to: `tools.okta`, or `core` and `ai`. */
export function getActionScopeGroup(scope: ScopeRead): string | null {
  const key = getActionScopeKey(scope)
  if (!key) return null
  const segments = key.split(".")
  if (segments[0] === "tools" && segments.length > 2) {
    return `${segments[0]}.${segments[1]}`
  }
  return segments[0]
}

function isActionScopeResource(resource: string): boolean {
  return resource === "action" || resource.startsWith("action:")
}

function getActionScopeTarget(scope: ScopeRead): string | null {
  const sourceRef = scope.source_ref?.trim()
  if (sourceRef) return sourceRef

  if (scope.resource.startsWith("action:")) {
    const resourceTarget = scope.resource.slice("action:".length).trim()
    if (resourceTarget) return resourceTarget
  }

  if (scope.name.startsWith("action:") && scope.name.endsWith(":execute")) {
    const nameTarget = scope.name.slice("action:".length, -":execute".length)
    if (nameTarget.trim()) return nameTarget.trim()
  }

  return null
}

// Replaced by `workspace_sync:push` and `workspace_sync:pull`. Migrated roles
// keep them until a contract migration, and older app versions still honor them
// as push and pull. The editors list them under Git sync, show Custom while one
// is selected, and drop them on any edit.
const DEPRECATED_SCOPE_NAMES = new Set(["workflow:sync", "workspace_sync:sync"])

/**
 * Return `selected` without deprecated sync scopes. The permission editors
 * call it on every edit so a saved role never keeps legacy Git sync access the
 * editor did not show.
 */
export function withoutDeprecatedScopes(
  selected: Iterable<string>,
  scopes: ScopeRead[]
): Set<string> {
  const deprecatedIds = new Set(
    scopes.filter((s) => DEPRECATED_SCOPE_NAMES.has(s.name)).map((s) => s.id)
  )
  return new Set([...selected].filter((id) => !deprecatedIds.has(id)))
}

/**
 * Get scopes that match a category's resources
 */
export function getCategoryScopes(
  categoryResources: string[],
  scopes: ScopeRead[]
): ScopeRead[] {
  return scopes.filter((s) => {
    // `workflow:sync` granted Git sync, so it lives with the Git sync scopes,
    // where setting a level removes it.
    const resource = s.name === "workflow:sync" ? "workspace_sync" : s.resource
    return categoryResources.some(
      (r) => resource === r || resource.startsWith(`${r}:`)
    )
  })
}

/**
 * Get scopes that should be selected for a given permission level
 */
export function getScopesForLevel(
  categoryResources: string[],
  scopes: ScopeRead[],
  level: PermissionLevel
): string[] {
  if (level === "none" || level === "mixed") return []

  const categoryScopes = getCategoryScopes(categoryResources, scopes)
  const actionsForLevel = LEVEL_ACTIONS[level as keyof typeof LEVEL_ACTIONS]
  if (!actionsForLevel) return []

  return categoryScopes
    .filter((s) => {
      const action = s.action.split(":")[0]
      return actionsForLevel.includes(action)
    })
    .map((s) => s.id)
}

/**
 * Determine the current permission level for a category based on selected scopes
 * This is the inverse of getScopesForLevel - it checks if selected scopes match a level exactly
 */
export function getCategoryPermissionLevel(
  categoryResources: string[],
  scopes: ScopeRead[],
  selectedScopeIds: Set<string>
): PermissionLevel {
  const allCategoryScopes = getCategoryScopes(categoryResources, scopes)
  const categoryScopes = allCategoryScopes.filter(
    (s) => !DEPRECATED_SCOPE_NAMES.has(s.name)
  )
  const hasDeprecatedSelected = allCategoryScopes.some(
    (s) => DEPRECATED_SCOPE_NAMES.has(s.name) && selectedScopeIds.has(s.id)
  )

  const selectedInCategory = categoryScopes.filter((s) =>
    selectedScopeIds.has(s.id)
  )

  // Older app versions still honor a deprecated scope as push and pull.
  if (hasDeprecatedSelected) return "mixed"
  if (selectedInCategory.length === 0) return "none"

  // Check each level by comparing selected scopes to expected scopes for that level
  const selectedCategoryIds = new Set(selectedInCategory.map((s) => s.id))
  const expectedReadScopeIds = new Set(
    getScopesForLevel(categoryResources, scopes, "read")
  )

  for (const level of ["admin", "write", "execute", "read"] as const) {
    const expectedScopeIds = new Set(
      getScopesForLevel(categoryResources, scopes, level)
    )
    if (expectedScopeIds.size === 0) continue

    // Skip redundant levels (e.g., categories without any `execute` scopes where
    // `execute` would otherwise match exactly the `read` scope set).
    if (level !== "read") {
      if (
        expectedScopeIds.size === expectedReadScopeIds.size &&
        [...expectedScopeIds].every((id) => expectedReadScopeIds.has(id))
      ) {
        continue
      }
    }

    // Exact match check
    if (
      expectedScopeIds.size === selectedCategoryIds.size &&
      [...expectedScopeIds].every((id) => selectedCategoryIds.has(id))
    ) {
      return level
    }
  }

  return "mixed"
}

/**
 * Group scopes by their resource type
 */
export function groupScopesByResource(
  scopes: ScopeRead[]
): Record<string, ScopeRead[]> {
  return scopes.reduce(
    (acc, scope) => {
      const resource = scope.resource
      if (!acc[resource]) {
        acc[resource] = []
      }
      acc[resource].push(scope)
      return acc
    },
    {} as Record<string, ScopeRead[]>
  )
}

/** Mirrors `is_org_level_role` in tracecat/authz/scopes.py. */
export function isOrgLevelRole(role: { scopes?: ScopeRead[] }): boolean {
  return (role.scopes ?? []).some((scope) => scope.name.startsWith("org:"))
}

/**
 * Roles to offer when editing an assignment. A current role that no longer
 * fits the scope is returned separately so the dialog can still show it.
 */
export function rolesForAssignmentEdit<
  T extends { id: string; scopes?: ScopeRead[] },
>(
  roles: T[],
  workspaceId: string | null,
  currentRoleId: string
): { options: T[]; legacy: T | undefined } {
  const options = rolesForScope(roles, workspaceId)
  const legacy = options.some((role) => role.id === currentRoleId)
    ? undefined
    : roles.find((role) => role.id === currentRoleId)
  return { options, legacy }
}

/** Roles assignable at a scope: org roles only org-wide; workspace roles anywhere. */
export function rolesForScope<T extends { scopes?: ScopeRead[] }>(
  roles: T[],
  workspaceId: string | null
): T[] {
  return workspaceId === null
    ? roles
    : roles.filter((role) => !isOrgLevelRole(role))
}

/** Abbreviate a role name to its uppercased word initials. */
export function abbreviateRoleName(name: string): string {
  return name
    .split(/\s+/)
    .filter(Boolean)
    .map((word) => word[0])
    .join("")
    .toUpperCase()
}

/** Abbreviate a name to its first three non-space characters, uppercased. */
export function abbreviateName(name: string): string {
  return name.replace(/\s+/g, "").slice(0, 3).toUpperCase()
}

/** Map an organization role slug to the tier shown in the members table. */
export function organizationTier(
  roleSlug: string | null | undefined
): "Owner" | "Admin" | "Member" {
  switch (roleSlug) {
    case "organization-owner":
      return "Owner"
    case "organization-admin":
      return "Admin"
    default:
      return "Member"
  }
}
