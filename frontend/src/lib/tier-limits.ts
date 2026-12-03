import type {
  OrganizationTierRead,
  tracecat_ee__admin__organizations__schemas__OrgRead as OrgRead,
  TierRead,
} from "@/client"
import {
  TIER_ENTITLEMENTS,
  type TierEntitlementsFormValue,
} from "@/lib/tier-entitlements"

/** Limit fields managed in the admin tier and organization override UIs. */
export type TierLimitKey =
  | "max_concurrent_actions"
  | "max_concurrent_tool_calls"
  | "max_concurrent_agent_turns"
  | "max_action_executions_per_workflow"
  | "api_rate_limit"
  | "api_burst_capacity"

/** Metadata describing one tier resource limit field. */
export type TierLimitDefinition = {
  key: TierLimitKey
  label: string
  orgLabel: string
  description: string
  inputAriaLabel: string
}

/** A logical section of related tier limits. */
export type TierLimitGroup = {
  id: "concurrency" | "per_run" | "api"
  title: string
  description: string
  fields: readonly TierLimitDefinition[]
}

/** Grouped tier limits matching the admin tier settings layout. */
export const TIER_LIMIT_GROUPS: readonly TierLimitGroup[] = [
  {
    id: "concurrency",
    title: "Concurrency",
    description:
      "How much can run at once per organization. At the limit, work waits and then continues. Nothing fails.",
    fields: [
      {
        key: "max_concurrent_actions",
        label: "Actions",
        orgLabel: "Concurrent actions",
        description: "Workflow actions running at the same time.",
        inputAriaLabel: "Concurrent actions",
      },
      {
        key: "max_concurrent_tool_calls",
        label: "Agent tool calls",
        orgLabel: "Concurrent tool calls",
        description: "Tool calls agents make at the same time.",
        inputAriaLabel: "Concurrent tool calls",
      },
      {
        key: "max_concurrent_agent_turns",
        label: "Agent turns",
        orgLabel: "Concurrent agent turns",
        description: "Agent turns running at the same time.",
        inputAriaLabel: "Concurrent agent turns",
      },
    ],
  },
  {
    id: "per_run",
    title: "Per run",
    description:
      "A hard cap on one workflow run. A run that reaches it fails and does not retry.",
    fields: [
      {
        key: "max_action_executions_per_workflow",
        label: "Actions per run",
        orgLabel: "Actions per run",
        description: "Total actions one run may execute.",
        inputAriaLabel: "Actions per run",
      },
    ],
  },
  {
    id: "api",
    title: "API",
    description: "Requests above the rate are rejected with 429.",
    fields: [
      {
        key: "api_rate_limit",
        label: "Requests per second",
        orgLabel: "API requests/s",
        description: "Steady rate per organization.",
        inputAriaLabel: "API requests per second",
      },
      {
        key: "api_burst_capacity",
        label: "Burst",
        orgLabel: "API burst",
        description: "Extra requests allowed in a short spike.",
        inputAriaLabel: "API burst",
      },
    ],
  },
]

/** Flat list of all editable tier limits in display order. */
export const TIER_LIMIT_FIELDS: readonly TierLimitDefinition[] =
  TIER_LIMIT_GROUPS.flatMap((group) => group.fields)

/** Resolved organization-to-tier assignment summary for tables and panels. */
export type OrgTierSummary = {
  organization: OrgRead
  orgTier: OrganizationTierRead | null
  effectiveTier: TierRead | null
  effectiveTierId: string | null
  isInheritedDefault: boolean
  overrideCount: number
}

/** One human-readable field diff shown before saving tier changes. */
export type TierChangeSummaryItem = {
  key: string
  label: string
  from: string
  to: string
}

/** Snapshot of editable tier fields used to compute pre-save diffs. */
export type TierEditableSnapshot = {
  display_name: string
  sort_order: number
  is_default: boolean
  is_active: boolean
  max_concurrent_actions: number | null
  max_concurrent_tool_calls: number | null
  max_concurrent_agent_turns: number | null
  max_action_executions_per_workflow: number | null
  api_rate_limit: number | null
  api_burst_capacity: number | null
  max_concurrent_workflows?: number | null
  entitlements: TierEntitlementsFormValue
}

/** Format a numeric tier limit, displaying `Unlimited` for null/undefined. */
export function formatTierLimit(value: number | null | undefined): string {
  if (value == null) {
    return "Unlimited"
  }
  return value.toLocaleString()
}

/**
 * Parse a positive integer string from a limit input.
 * Returns `null` when empty, zero, negative, non-integer, or non-finite.
 */
export function parsePositiveInteger(raw: string): number | null {
  const trimmed = raw.trim()
  if (!/^\d+$/.test(trimmed)) {
    return null
  }
  const parsed = Number(trimmed)
  if (!Number.isSafeInteger(parsed) || parsed < 1) {
    return null
  }
  return parsed
}

/** Count active numeric limit overrides on an organization tier assignment. */
export function countOrgLimitOverrides(
  orgTier: OrganizationTierRead | null | undefined
): number {
  if (!orgTier) {
    return 0
  }
  let count = 0
  for (const field of TIER_LIMIT_FIELDS) {
    if (orgTier[field.key] != null) {
      count += 1
    }
  }
  if (orgTier.max_concurrent_workflows != null) {
    count += 1
  }
  return count
}

/**
 * Resolve every organization's effective tier (assigned tier or active default
 * fallback) along with per-tier organization and override counts.
 */
export function resolveOrgTierAssignments(
  organizations: readonly OrgRead[],
  orgTiers: readonly OrganizationTierRead[],
  tiers: readonly TierRead[]
): {
  orgSummaries: OrgTierSummary[]
  orgCountByTierId: Map<string, number>
  overrideOrgCountByTierId: Map<string, number>
  defaultTier: TierRead | null
} {
  const tiersById = new Map(tiers.map((tier) => [tier.id, tier]))
  const defaultTier =
    tiers.find((tier) => tier.is_default && tier.is_active) ?? null
  const orgTiersByOrgId = new Map(
    orgTiers.map((orgTier) => [orgTier.organization_id, orgTier])
  )

  const orgCountByTierId = new Map<string, number>()
  const overrideOrgCountByTierId = new Map<string, number>()

  const orgSummaries: OrgTierSummary[] = [...organizations]
    .sort((a, b) => a.name.localeCompare(b.name))
    .map((organization) => {
      const orgTier = orgTiersByOrgId.get(organization.id) ?? null
      const assignedTier = orgTier
        ? (orgTier.tier ?? tiersById.get(orgTier.tier_id) ?? null)
        : null
      const effectiveTier = assignedTier ?? defaultTier
      const effectiveTierId = effectiveTier?.id ?? orgTier?.tier_id ?? null
      const overrideCount = countOrgLimitOverrides(orgTier)

      if (effectiveTierId) {
        orgCountByTierId.set(
          effectiveTierId,
          (orgCountByTierId.get(effectiveTierId) ?? 0) + 1
        )
        if (overrideCount > 0) {
          overrideOrgCountByTierId.set(
            effectiveTierId,
            (overrideOrgCountByTierId.get(effectiveTierId) ?? 0) + 1
          )
        }
      }

      return {
        organization,
        orgTier,
        effectiveTier,
        effectiveTierId,
        isInheritedDefault: assignedTier == null && defaultTier != null,
        overrideCount,
      }
    })

  return {
    orgSummaries,
    orgCountByTierId,
    overrideOrgCountByTierId,
    defaultTier,
  }
}

/** Compute human-readable changes between a saved tier and current form values. */
export function computeTierChanges(
  initial: TierEditableSnapshot,
  current: TierEditableSnapshot
): TierChangeSummaryItem[] {
  const changes: TierChangeSummaryItem[] = []

  if (initial.display_name !== current.display_name) {
    changes.push({
      key: "display_name",
      label: "Name",
      from: initial.display_name,
      to: current.display_name || "(empty)",
    })
  }
  if (initial.sort_order !== current.sort_order) {
    changes.push({
      key: "sort_order",
      label: "Sort order",
      from: String(initial.sort_order),
      to: String(current.sort_order),
    })
  }
  if (initial.is_default !== current.is_default) {
    changes.push({
      key: "is_default",
      label: "Default tier",
      from: initial.is_default ? "On" : "Off",
      to: current.is_default ? "On" : "Off",
    })
  }
  if (initial.is_active !== current.is_active) {
    changes.push({
      key: "is_active",
      label: "Active",
      from: initial.is_active ? "Active" : "Inactive",
      to: current.is_active ? "Active" : "Inactive",
    })
  }

  for (const field of TIER_LIMIT_FIELDS) {
    const oldVal = initial[field.key]
    const nextVal = current[field.key]
    if (oldVal !== nextVal) {
      changes.push({
        key: field.key,
        label: field.label,
        from: formatTierLimit(oldVal),
        to: formatTierLimit(nextVal),
      })
    }
  }

  if (
    initial.max_concurrent_workflows !== undefined &&
    current.max_concurrent_workflows !== undefined &&
    initial.max_concurrent_workflows !== current.max_concurrent_workflows
  ) {
    changes.push({
      key: "max_concurrent_workflows",
      label: "Workflows (legacy)",
      from: formatTierLimit(initial.max_concurrent_workflows),
      to: formatTierLimit(current.max_concurrent_workflows),
    })
  }

  const addedFeatures: string[] = []
  const removedFeatures: string[] = []
  for (const entitlement of TIER_ENTITLEMENTS) {
    const wasEnabled = initial.entitlements[entitlement.key] === true
    const isEnabled = current.entitlements[entitlement.key] === true
    if (!wasEnabled && isEnabled) {
      addedFeatures.push(entitlement.label)
    } else if (wasEnabled && !isEnabled) {
      removedFeatures.push(entitlement.label)
    }
  }

  const totalFeatureChanges = addedFeatures.length + removedFeatures.length
  if (totalFeatureChanges > 0 && totalFeatureChanges <= 2) {
    for (const label of addedFeatures) {
      changes.push({
        key: `feature-add-${label}`,
        label,
        from: "Off",
        to: "On",
      })
    }
    for (const label of removedFeatures) {
      changes.push({
        key: `feature-remove-${label}`,
        label,
        from: "On",
        to: "Off",
      })
    }
  } else if (totalFeatureChanges > 2) {
    const parts: string[] = []
    if (addedFeatures.length > 0) {
      parts.push(`+${addedFeatures.length} on`)
    }
    if (removedFeatures.length > 0) {
      parts.push(`-${removedFeatures.length} off`)
    }
    changes.push({
      key: "features",
      label: "Features",
      from: `${countEnabledEntitlements(initial.entitlements)} on`,
      to: `${countEnabledEntitlements(current.entitlements)} on (${parts.join(", ")})`,
    })
  }

  return changes
}

function countEnabledEntitlements(
  entitlements: TierEntitlementsFormValue
): number {
  let count = 0
  for (const entitlement of TIER_ENTITLEMENTS) {
    if (entitlements[entitlement.key] === true) {
      count += 1
    }
  }
  return count
}
