"use client"

import { Cross2Icon } from "@radix-ui/react-icons"
import { useMemo, useState } from "react"
import type { TierRead } from "@/client"
import { AdminOrgTierDialog } from "@/components/admin/admin-org-tier-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { OrgTierSummary } from "@/lib/tier-limits"
import { cn } from "@/lib/utils"

/** Props for the organizations-by-tier panel on the admin tiers page. */
export interface AdminTierOrganizationsPanelProps {
  tiers: readonly TierRead[]
  orgSummaries: readonly OrgTierSummary[]
  orgCountByTierId?: ReadonlyMap<string, number>
  selectedTierId: string | null
  onSelectTier: (tierId: string) => void
  isLoading?: boolean
  error?: Error | null
}

/** Split panel for browsing organizations by tier and searching across all tiers. */
export function AdminTierOrganizationsPanel({
  tiers,
  orgSummaries,
  orgCountByTierId,
  selectedTierId,
  onSelectTier,
  isLoading = false,
  error = null,
}: AdminTierOrganizationsPanelProps) {
  const [searchQuery, setSearchQuery] = useState("")
  const [activeOrgId, setActiveOrgId] = useState<string | null>(null)

  const effectiveSelectedTierId = useMemo(() => {
    if (selectedTierId && tiers.some((tier) => tier.id === selectedTierId)) {
      return selectedTierId
    }
    return tiers[0]?.id ?? null
  }, [selectedTierId, tiers])

  const selectedTier = useMemo(
    () => tiers.find((tier) => tier.id === effectiveSelectedTierId) ?? null,
    [tiers, effectiveSelectedTierId]
  )

  const normalizedQuery = searchQuery.trim().toLowerCase()
  const isSearching = normalizedQuery.length > 0

  const visibleOrgs = useMemo(() => {
    if (isSearching) {
      return orgSummaries.filter(
        (summary) =>
          summary.organization.name.toLowerCase().includes(normalizedQuery) ||
          summary.organization.slug.toLowerCase().includes(normalizedQuery)
      )
    }
    if (!effectiveSelectedTierId) {
      return []
    }
    return orgSummaries.filter(
      (summary) => summary.effectiveTierId === effectiveSelectedTierId
    )
  }, [isSearching, normalizedQuery, orgSummaries, effectiveSelectedTierId])

  let rightHeading = "Organizations"
  if (isSearching) {
    rightHeading = "Search results in all tiers"
  } else if (selectedTier) {
    rightHeading = `Organizations on ${selectedTier.display_name}`
  }

  return (
    <section className="space-y-4">
      <div className="space-y-1">
        <h3 className="text-base font-semibold tracking-tight">
          Organizations by tier
        </h3>
        <p className="text-sm text-muted-foreground">
          Pick a tier to list its organizations, or search by name across all
          tiers. Click an organization to edit its tier or limit overrides.
        </p>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-[minmax(0,1fr)_minmax(0,1.35fr)]">
        <div className="rounded-md border border-border p-4 space-y-2.5">
          <h4 className="text-xs font-medium text-muted-foreground">Tiers</h4>
          {tiers.length === 0 ? (
            <p className="py-2 text-xs text-muted-foreground">
              No tiers configured.
            </p>
          ) : (
            <div className="space-y-1.5">
              {tiers.map((tier) => {
                const count = orgCountByTierId
                  ? (orgCountByTierId.get(tier.id) ?? 0)
                  : undefined
                const isPressed =
                  !isSearching && tier.id === effectiveSelectedTierId
                let countLabel = "—"
                if (count !== undefined) {
                  countLabel = `${count} ${count === 1 ? "org" : "orgs"}`
                }

                return (
                  <button
                    key={tier.id}
                    type="button"
                    aria-pressed={isPressed}
                    onClick={() => {
                      onSelectTier(tier.id)
                      setSearchQuery("")
                    }}
                    className={cn(
                      "flex w-full items-center justify-between gap-2 rounded-md border px-3 py-2 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                      isPressed
                        ? "border-foreground/30 bg-muted font-medium text-foreground"
                        : "border-border bg-background text-foreground hover:bg-muted/50"
                    )}
                  >
                    <span className="flex min-w-0 items-center gap-1.5 truncate">
                      <span
                        className={cn(
                          "truncate",
                          !tier.is_active && "text-muted-foreground"
                        )}
                      >
                        {tier.display_name}
                      </span>
                      {tier.is_default ? (
                        <Badge
                          variant="outline"
                          className="shrink-0 px-1.5 py-0 text-[10px] font-normal text-muted-foreground"
                        >
                          Default
                        </Badge>
                      ) : null}
                      {!tier.is_active ? (
                        <Badge
                          variant="secondary"
                          className="shrink-0 px-1.5 py-0 text-[10px] font-normal text-muted-foreground"
                        >
                          Inactive
                        </Badge>
                      ) : null}
                    </span>
                    <span className="shrink-0 tabular-nums text-muted-foreground">
                      {countLabel}
                    </span>
                  </button>
                )
              })}
            </div>
          )}
        </div>

        <div className="rounded-md border border-border p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h4 className="text-xs font-medium text-muted-foreground">
              {rightHeading}
            </h4>
            {!isLoading && !error ? (
              <span className="text-xs tabular-nums text-muted-foreground">
                {visibleOrgs.length}{" "}
                {visibleOrgs.length === 1 ? "organization" : "organizations"}
              </span>
            ) : null}
          </div>

          <div className="relative flex items-center">
            <Input
              type="text"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
              placeholder="Search organizations by name, across all tiers"
              aria-label="Search organizations"
              className="h-8 pr-8 text-xs focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            />
            {isSearching ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                aria-label="Clear organization search"
                onClick={() => setSearchQuery("")}
                className="absolute right-1 size-6 p-0 text-muted-foreground hover:text-foreground"
              >
                <Cross2Icon className="size-3.5" />
              </Button>
            ) : null}
          </div>

          {isLoading ? (
            <p className="py-4 text-xs text-muted-foreground">
              Loading organizations...
            </p>
          ) : error ? (
            <p className="py-4 text-xs text-destructive" role="alert">
              Failed to load organizations. Refresh the page to try again.
            </p>
          ) : visibleOrgs.length === 0 ? (
            <p className="py-4 text-xs text-muted-foreground">
              {isSearching
                ? "No organization matches. Check the spelling, or clear the search to browse by tier."
                : "No organizations on this tier."}
            </p>
          ) : (
            <div className="divide-y divide-border">
              {visibleOrgs.map((summary) => {
                const { organization, effectiveTier, overrideCount } = summary
                const overrideLabel =
                  overrideCount === 1
                    ? "1 override"
                    : `${overrideCount} overrides`

                return (
                  <button
                    key={organization.id}
                    type="button"
                    onClick={() => setActiveOrgId(organization.id)}
                    className="flex w-full items-center justify-between gap-3 px-1.5 py-2 text-left text-xs transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                  >
                    <div className="min-w-0">
                      <span className="font-medium text-foreground">
                        {organization.name}
                      </span>
                      {!organization.is_active ? (
                        <span className="ml-2 text-muted-foreground">
                          (Inactive)
                        </span>
                      ) : null}
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      {effectiveTier ? (
                        <Badge
                          variant="secondary"
                          className="px-2 py-0 text-[11px] font-normal"
                        >
                          {effectiveTier.display_name}
                        </Badge>
                      ) : (
                        <Badge
                          variant="outline"
                          className="px-2 py-0 text-[11px] font-normal text-muted-foreground"
                        >
                          Unassigned
                        </Badge>
                      )}
                      {overrideCount > 0 ? (
                        <Badge
                          variant="outline"
                          className="border-blue-500/30 bg-blue-500/10 px-2 py-0 text-[11px] font-normal text-blue-700 dark:text-blue-300"
                        >
                          {overrideLabel}
                        </Badge>
                      ) : null}
                    </div>
                  </button>
                )
              })}
            </div>
          )}
        </div>
      </div>

      {activeOrgId ? (
        <AdminOrgTierDialog
          orgId={activeOrgId}
          open
          onOpenChange={(isOpen) => {
            if (!isOpen) {
              setActiveOrgId(null)
            }
          }}
        />
      ) : null}
    </section>
  )
}
