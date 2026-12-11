import type {
  OrganizationTierRead,
  tracecat_ee__admin__organizations__schemas__OrgRead as OrgRead,
  TierRead,
} from "@/client"
import {
  TIER_ENTITLEMENT_GROUPS,
  TIER_ENTITLEMENT_KEYS,
  withDefaultTierEntitlements,
} from "@/lib/tier-entitlements"
import {
  computeTierChanges,
  formatTierLimit,
  parsePositiveInteger,
  resolveOrgTierAssignments,
  type TierEditableSnapshot,
} from "@/lib/tier-limits"

function makeTier(overrides: Partial<TierRead> = {}): TierRead {
  return {
    id: "tier-1",
    display_name: "Starter",
    max_concurrent_workflows: null,
    max_action_executions_per_workflow: 10000,
    max_concurrent_actions: 20,
    max_concurrent_tool_calls: 10,
    max_concurrent_agent_turns: 5,
    api_rate_limit: 20,
    api_burst_capacity: 40,
    entitlements: { case_addons: true, git_sync: true },
    is_default: true,
    sort_order: 0,
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  }
}

function makeOrg(overrides: Partial<OrgRead> = {}): OrgRead {
  return {
    id: "org-1",
    name: "Northwind",
    slug: "northwind",
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  }
}

function makeOrgTier(
  overrides: Partial<OrganizationTierRead> = {}
): OrganizationTierRead {
  return {
    id: "org-tier-1",
    organization_id: "org-1",
    tier_id: "tier-1",
    max_concurrent_workflows: null,
    max_action_executions_per_workflow: null,
    max_concurrent_actions: null,
    max_concurrent_tool_calls: null,
    max_concurrent_agent_turns: null,
    api_rate_limit: null,
    api_burst_capacity: null,
    entitlement_overrides: null,
    stripe_customer_id: null,
    stripe_subscription_id: null,
    expires_at: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    tier: null,
    ...overrides,
  }
}

describe("tier entitlement grouping", () => {
  it("covers every backend entitlement key exactly once", () => {
    const groupedKeys = TIER_ENTITLEMENT_GROUPS.flatMap((group) =>
      group.items.map((item) => item.key)
    )
    expect(new Set(groupedKeys).size).toBe(groupedKeys.length)
    expect(new Set(groupedKeys)).toEqual(new Set(TIER_ENTITLEMENT_KEYS))
  })
})

describe("parsePositiveInteger and formatTierLimit", () => {
  it("accepts positive integers and rejects zero, negatives, decimals, and text", () => {
    expect(parsePositiveInteger("1")).toBe(1)
    expect(parsePositiveInteger(" 250 ")).toBe(250)
    expect(parsePositiveInteger("0")).toBeNull()
    expect(parsePositiveInteger("-5")).toBeNull()
    expect(parsePositiveInteger("2.5")).toBeNull()
    expect(parsePositiveInteger("")).toBeNull()
    expect(parsePositiveInteger("abc")).toBeNull()
  })

  it("formats null limits as Unlimited and numbers with separators", () => {
    expect(formatTierLimit(null)).toBe("Unlimited")
    expect(formatTierLimit(undefined)).toBe("Unlimited")
    expect(formatTierLimit(50000)).toBe((50000).toLocaleString())
  })
})

describe("resolveOrgTierAssignments", () => {
  it("resolves explicit tiers, inherits the active default tier, and counts overrides", () => {
    const starter = makeTier({
      id: "tier-starter",
      display_name: "Starter",
      is_default: true,
    })
    const enterprise = makeTier({
      id: "tier-ent",
      display_name: "Enterprise",
      is_default: false,
    })
    const orgA = makeOrg({ id: "org-a", name: "Beta Org", slug: "beta" })
    const orgB = makeOrg({ id: "org-b", name: "Alpha Org", slug: "alpha" })
    const orgC = makeOrg({ id: "org-c", name: "Gamma Org", slug: "gamma" })

    const orgTiers = [
      makeOrgTier({
        id: "ot-1",
        organization_id: "org-a",
        tier_id: "tier-ent",
        tier: enterprise,
        max_concurrent_actions: 500,
        max_concurrent_tool_calls: 100,
      }),
      makeOrgTier({
        id: "ot-2",
        organization_id: "org-c",
        tier_id: "tier-starter",
        tier: starter,
      }),
    ]

    const result = resolveOrgTierAssignments([orgA, orgB, orgC], orgTiers, [
      starter,
      enterprise,
    ])

    expect(result.orgSummaries.map((s) => s.organization.name)).toEqual([
      "Alpha Org",
      "Beta Org",
      "Gamma Org",
    ])
    expect(result.orgSummaries[0].effectiveTier?.id).toBe("tier-starter")
    expect(result.orgSummaries[0].isInheritedDefault).toBe(true)
    expect(result.orgSummaries[1].effectiveTier?.id).toBe("tier-ent")
    expect(result.orgSummaries[1].overrideCount).toBe(2)

    expect(result.orgCountByTierId.get("tier-starter")).toBe(2)
    expect(result.orgCountByTierId.get("tier-ent")).toBe(1)
    expect(result.overrideOrgCountByTierId.get("tier-ent")).toBe(1)
    expect(result.overrideOrgCountByTierId.get("tier-starter")).toBeUndefined()
  })
})

describe("computeTierChanges", () => {
  it("summarizes limit changes and groups more than two feature changes", () => {
    const baseEntitlements = withDefaultTierEntitlements({
      case_addons: true,
      git_sync: true,
    })
    const initial: TierEditableSnapshot = {
      display_name: "Enterprise",
      sort_order: 1,
      is_default: false,
      is_active: true,
      max_concurrent_actions: 200,
      max_concurrent_tool_calls: null,
      max_concurrent_agent_turns: 20,
      max_action_executions_per_workflow: 50000,
      api_rate_limit: 100,
      api_burst_capacity: 200,
      entitlements: baseEntitlements,
    }
    const next: TierEditableSnapshot = {
      ...initial,
      max_concurrent_actions: null,
      max_concurrent_tool_calls: 50,
      entitlements: {
        ...baseEntitlements,
        forms: true,
        tunnels: true,
        git_sync: false,
      },
    }

    const changes = computeTierChanges(initial, next)
    expect(changes).toEqual([
      {
        key: "max_concurrent_actions",
        label: "Actions",
        from: "200",
        to: "Unlimited",
      },
      {
        key: "max_concurrent_tool_calls",
        label: "Agent tool calls",
        from: "Unlimited",
        to: "50",
      },
      {
        key: "features",
        label: "Features",
        from: "2 on",
        to: "3 on (+2 on, -1 off)",
      },
    ])
  })
})
