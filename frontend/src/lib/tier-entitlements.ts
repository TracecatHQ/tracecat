import { z } from "zod"
import {
  $EntitlementsDict,
  type EntitlementsDict,
  type TierRead,
} from "@/client"

/** Key of a feature entitlement defined in the backend tier schema. */
export type TierEntitlementKey = keyof EntitlementsDict

/** Full boolean map of all known tier entitlements for form state. */
export type TierEntitlementsFormValue = Record<TierEntitlementKey, boolean>

/** Metadata for one feature entitlement. */
export type TierEntitlementDefinition = {
  key: TierEntitlementKey
  label: string
  description?: string
}

/** A named product area containing related feature entitlements. */
export type TierEntitlementGroup = {
  id: string
  title: string
  items: TierEntitlementDefinition[]
}

const ENTITLEMENT_PROPERTIES = $EntitlementsDict.properties

/** All feature entitlement keys from the generated API schema. */
export const TIER_ENTITLEMENT_KEYS = Object.keys(
  ENTITLEMENT_PROPERTIES
) as TierEntitlementKey[]

/** Zod schema validating a full entitlements form value. */
export const tierEntitlementsSchema = z.object(
  Object.fromEntries(TIER_ENTITLEMENT_KEYS.map((key) => [key, z.boolean()]))
)

/** Flat list of all feature entitlements with labels and descriptions. */
export const TIER_ENTITLEMENTS: TierEntitlementDefinition[] =
  TIER_ENTITLEMENT_KEYS.map((key) => ({
    key,
    label: ENTITLEMENT_PROPERTIES[key].title,
    description: ENTITLEMENT_PROPERTIES[key].description,
  }))

const ENTITLEMENT_BY_KEY = new Map<
  TierEntitlementKey,
  TierEntitlementDefinition
>(TIER_ENTITLEMENTS.map((item) => [item.key, item]))

const ENTITLEMENT_GROUP_SPECS: ReadonlyArray<{
  id: string
  title: string
  keys: readonly TierEntitlementKey[]
}> = [
  {
    id: "agents",
    title: "Agents",
    keys: [
      "agent_addons",
      "agent_channels",
      "workspace_chat",
      "agent_runtime_workflows",
      "agent_runtime_preview",
      "agent_channels_preview",
    ],
  },
  {
    id: "cases",
    title: "Cases",
    keys: ["case_addons", "custom_views", "case_import_export", "forms"],
  },
  {
    id: "automation",
    title: "Automation",
    keys: [
      "custom_registry",
      "git_sync",
      "table_triggers",
      "object_triggers",
      "trigger_targets",
      "event_queue",
      "semantic_search",
    ],
  },
  {
    id: "organization",
    title: "Organization",
    keys: [
      "rbac_addons",
      "service_accounts",
      "multi_workspace",
      "external_secret_stores",
      "tunnels",
      "custom_branding",
    ],
  },
]

/** Feature entitlements grouped by product area, with a fallback group for newly added keys. */
export const TIER_ENTITLEMENT_GROUPS: readonly TierEntitlementGroup[] =
  buildTierEntitlementGroups()

function buildTierEntitlementGroups(): TierEntitlementGroup[] {
  const assigned = new Set<TierEntitlementKey>()
  const groups: TierEntitlementGroup[] = []

  for (const spec of ENTITLEMENT_GROUP_SPECS) {
    const items: TierEntitlementDefinition[] = []
    for (const key of spec.keys) {
      const definition = ENTITLEMENT_BY_KEY.get(key)
      if (definition) {
        items.push(definition)
        assigned.add(key)
      }
    }
    if (items.length > 0) {
      groups.push({ id: spec.id, title: spec.title, items })
    }
  }

  const unassigned = TIER_ENTITLEMENTS.filter((item) => !assigned.has(item.key))
  if (unassigned.length > 0) {
    groups.push({ id: "other", title: "Other", items: unassigned })
  }

  return groups
}

/** Return the enabled feature entitlements on a tier. */
export function getEnabledTierEntitlements(
  tier: Pick<TierRead, "entitlements">
): TierEntitlementDefinition[] {
  return TIER_ENTITLEMENTS.filter(
    (entitlement) => tier.entitlements[entitlement.key] === true
  )
}

/** Fill missing entitlement keys with `false` for controlled form defaults. */
export function withDefaultTierEntitlements(
  entitlements?: EntitlementsDict | null
): TierEntitlementsFormValue {
  const resolved = {} as TierEntitlementsFormValue
  for (const key of TIER_ENTITLEMENT_KEYS) {
    resolved[key] = entitlements?.[key] ?? false
  }
  return resolved
}
