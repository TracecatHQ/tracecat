"use client"

import {
  ArrowDownIcon,
  ArrowUpIcon,
  CaretSortIcon,
  DotsHorizontalIcon,
} from "@radix-ui/react-icons"
import { AlertTriangleIcon } from "lucide-react"
import { type ReactNode, useMemo, useState } from "react"
import type { TierRead } from "@/client"
import { AdminTierEditDialog } from "@/components/admin/admin-tier-edit-dialog"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { PageToolbar } from "@/components/page-toolbar"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { toast } from "@/components/ui/use-toast"
import { useAdminTiers } from "@/hooks/use-admin"
import { useFeatureFlag } from "@/hooks/use-feature-flags"
import {
  getEnabledTierEntitlements,
  TIER_ENTITLEMENT_GROUPS,
  TIER_ENTITLEMENTS,
} from "@/lib/tier-entitlements"
import { formatTierLimit } from "@/lib/tier-limits"
import { cn } from "@/lib/utils"

type TierSortKey =
  | "display_name"
  | "orgs"
  | "max_concurrent_actions"
  | "max_concurrent_tool_calls"
  | "max_concurrent_agent_turns"
  | "max_action_executions_per_workflow"
  | "api_rate_limit"
  | "features"

type TierSortState = {
  key: TierSortKey
  direction: "asc" | "desc"
} | null

function compareNullableLimit(
  a: number | null | undefined,
  b: number | null | undefined
): number {
  const numA = a ?? Number.POSITIVE_INFINITY
  const numB = b ?? Number.POSITIVE_INFINITY
  return numA - numB
}

/** Props for the admin tiers table. */
export interface AdminTiersTableProps {
  orgCountByTierId?: ReadonlyMap<string, number>
  overrideOrgCountByTierId?: ReadonlyMap<string, number>
  orgsUnavailable?: boolean
  selectedTierId?: string | null
  onSelectTierOrgs?: (tierId: string) => void
  /** Create actions shown at the right end of the toolbar. */
  actions?: ReactNode
  /** Page-level notice shown in a band under the toolbar. */
  notice?: ReactNode
}

/** Table listing platform tiers with concurrency limits, org counts, and feature counts. */
export function AdminTiersTable({
  orgCountByTierId,
  overrideOrgCountByTierId,
  orgsUnavailable = false,
  selectedTierId,
  onSelectTierOrgs,
  actions,
  notice,
}: AdminTiersTableProps) {
  const [filterText, setFilterText] = useState("")
  const [sortState, setSortState] = useState<TierSortState>(null)
  const [editTierId, setEditTierId] = useState<string | null>(null)
  const [selectedTier, setSelectedTier] = useState<TierRead | null>(null)
  const { tiers, deleteTier } = useAdminTiers()
  const { isFeatureEnabled, hasFeatureData } = useFeatureFlag()

  const showConcurrencyOffBanner =
    hasFeatureData && !isFeatureEnabled("workflow-concurrency-limits")
  const hasOrgCounts = !orgsUnavailable && orgCountByTierId !== undefined
  const activeSortState =
    sortState?.key === "orgs" && !hasOrgCounts ? null : sortState

  function handleToggleSort(key: TierSortKey) {
    if (key === "orgs" && !hasOrgCounts) {
      return
    }
    setSortState((prev) => {
      if (!prev || prev.key !== key) {
        return { key, direction: "asc" }
      }
      if (prev.direction === "asc") {
        return { key, direction: "desc" }
      }
      return null
    })
  }

  const filteredTiers = useMemo(() => {
    const list = tiers ?? []
    const query = filterText.trim().toLowerCase()
    const matching = query
      ? list.filter((tier) => tier.display_name.toLowerCase().includes(query))
      : list

    if (!activeSortState) {
      return matching
    }

    const factor = activeSortState.direction === "asc" ? 1 : -1
    return [...matching].sort((a, b) => {
      let cmp = 0
      switch (activeSortState.key) {
        case "display_name":
          cmp = a.display_name.localeCompare(b.display_name)
          break
        case "orgs":
          cmp =
            (orgCountByTierId?.get(a.id) ?? 0) -
            (orgCountByTierId?.get(b.id) ?? 0)
          break
        case "max_concurrent_actions":
          cmp = compareNullableLimit(
            a.max_concurrent_actions,
            b.max_concurrent_actions
          )
          break
        case "max_concurrent_tool_calls":
          cmp = compareNullableLimit(
            a.max_concurrent_tool_calls,
            b.max_concurrent_tool_calls
          )
          break
        case "max_concurrent_agent_turns":
          cmp = compareNullableLimit(
            a.max_concurrent_agent_turns,
            b.max_concurrent_agent_turns
          )
          break
        case "max_action_executions_per_workflow":
          cmp = compareNullableLimit(
            a.max_action_executions_per_workflow,
            b.max_action_executions_per_workflow
          )
          break
        case "api_rate_limit":
          cmp = compareNullableLimit(a.api_rate_limit, b.api_rate_limit)
          break
        case "features":
          cmp =
            getEnabledTierEntitlements(a).length -
            getEnabledTierEntitlements(b).length
          break
      }
      return cmp * factor
    })
  }, [tiers, filterText, activeSortState, orgCountByTierId])

  async function handleDeleteTier() {
    if (!selectedTier) {
      return
    }
    try {
      await deleteTier(selectedTier.id)
      toast({
        title: "Tier deleted",
        description: `${selectedTier.display_name} has been deleted.`,
      })
    } catch (error) {
      console.error("Failed to delete tier", error)
      toast({
        title: "Failed to delete tier",
        description:
          "The tier may have organizations assigned to it. Remove all assignments first.",
        variant: "destructive",
      })
    } finally {
      setSelectedTier(null)
    }
  }

  return (
    <div className="flex flex-col">
      <PageToolbar actions={actions}>
        <ListHeaderSearch
          placeholder="Search tiers..."
          aria-label="Filter tiers"
          value={filterText}
          onChange={(event) => setFilterText(event.target.value)}
        />
      </PageToolbar>
      {notice || showConcurrencyOffBanner ? (
        <div className="flex flex-col gap-2 border-b p-3">
          {notice}
          {showConcurrencyOffBanner ? (
            <Alert variant="warning">
              <AlertTriangleIcon className="size-4" />
              <AlertTitle>
                Concurrency limits are off for this deployment
              </AlertTitle>
              <AlertDescription>
                Concurrency and per-run values below are saved but not enforced
                until the{" "}
                <code className="rounded bg-amber-100/80 px-1 py-0.5 font-mono text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
                  workflow-concurrency-limits
                </code>{" "}
                flag is on. API rate limits remain enforced.
              </AlertDescription>
            </Alert>
          ) : null}
        </div>
      ) : null}

      <AlertDialog
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            setSelectedTier(null)
          }
        }}
      >
        <div className="w-full overflow-hidden border-b">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead
                  rowSpan={2}
                  aria-sort={getAriaSort("display_name", activeSortState)}
                  className="text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Tier"
                    sortKey="display_name"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  rowSpan={2}
                  aria-sort={
                    hasOrgCounts
                      ? getAriaSort("orgs", activeSortState)
                      : undefined
                  }
                  className="text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Orgs"
                    sortKey="orgs"
                    sortState={activeSortState}
                    disabled={!hasOrgCounts}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  colSpan={3}
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  Concurrency · work waits
                </TableHead>
                <TableHead className="border-l border-border text-xs whitespace-nowrap">
                  Per run · run fails
                </TableHead>
                <TableHead className="border-l border-border text-xs whitespace-nowrap">
                  API
                </TableHead>
                <TableHead
                  rowSpan={2}
                  aria-sort={getAriaSort("features", activeSortState)}
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Features"
                    sortKey="features"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead rowSpan={2} className="w-10 text-right">
                  <span className="sr-only">Actions</span>
                </TableHead>
              </TableRow>
              <TableRow className="hover:bg-transparent">
                <TableHead
                  aria-sort={getAriaSort(
                    "max_concurrent_actions",
                    activeSortState
                  )}
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Actions"
                    sortKey="max_concurrent_actions"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  aria-sort={getAriaSort(
                    "max_concurrent_tool_calls",
                    activeSortState
                  )}
                  className="text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Tool calls"
                    sortKey="max_concurrent_tool_calls"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  aria-sort={getAriaSort(
                    "max_concurrent_agent_turns",
                    activeSortState
                  )}
                  className="text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Agent turns"
                    sortKey="max_concurrent_agent_turns"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  aria-sort={getAriaSort(
                    "max_action_executions_per_workflow",
                    activeSortState
                  )}
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Actions per run"
                    sortKey="max_action_executions_per_workflow"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
                <TableHead
                  aria-sort={getAriaSort("api_rate_limit", activeSortState)}
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  <SortableHeaderButton
                    label="Requests/s"
                    sortKey="api_rate_limit"
                    sortState={activeSortState}
                    onSort={handleToggleSort}
                  />
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredTiers.length === 0 ? (
                <TableRow className="hover:bg-transparent">
                  <TableCell colSpan={9} className="p-0">
                    <ListEmptyState
                      title="No tiers found"
                      description="No tiers found matching your criteria."
                    />
                  </TableCell>
                </TableRow>
              ) : (
                filteredTiers.map((tier) => {
                  const orgCount = hasOrgCounts
                    ? (orgCountByTierId?.get(tier.id) ?? 0)
                    : null
                  const overrideOrgCount = hasOrgCounts
                    ? (overrideOrgCountByTierId?.get(tier.id) ?? 0)
                    : 0
                  const isSelected = selectedTierId === tier.id

                  return (
                    <TableRow
                      key={tier.id}
                      data-state={isSelected ? "selected" : undefined}
                    >
                      <TableCell className="whitespace-nowrap">
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            className={cn(
                              "text-xs font-medium hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring rounded-sm",
                              !tier.is_active && "text-muted-foreground"
                            )}
                            onClick={() => setEditTierId(tier.id)}
                          >
                            {tier.display_name}
                          </button>
                          {tier.is_default ? (
                            <Badge
                              variant="outline"
                              className="px-1.5 py-0 text-[11px] font-normal text-muted-foreground"
                            >
                              Default
                            </Badge>
                          ) : null}
                          {!tier.is_active ? (
                            <Badge
                              variant="secondary"
                              className="px-1.5 py-0 text-[11px] font-normal text-muted-foreground"
                            >
                              Inactive
                            </Badge>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums">
                        {orgCount === null ? (
                          <span className="text-muted-foreground">—</span>
                        ) : onSelectTierOrgs ? (
                          <button
                            type="button"
                            className="inline-flex items-center gap-1 rounded-sm text-left hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                            onClick={() => onSelectTierOrgs(tier.id)}
                          >
                            <span className="font-medium text-foreground">
                              {orgCount}
                            </span>
                            {overrideOrgCount > 0 ? (
                              <span className="text-muted-foreground">
                                · {overrideOrgCount}{" "}
                                {overrideOrgCount === 1
                                  ? "override"
                                  : "overrides"}
                              </span>
                            ) : null}
                          </button>
                        ) : (
                          <span>
                            {orgCount}
                            {overrideOrgCount > 0 ? (
                              <span className="text-muted-foreground">
                                {" "}
                                · {overrideOrgCount}{" "}
                                {overrideOrgCount === 1
                                  ? "override"
                                  : "overrides"}
                              </span>
                            ) : null}
                          </span>
                        )}
                      </TableCell>
                      <TableCell className="border-l border-border whitespace-nowrap">
                        <LimitCell value={tier.max_concurrent_actions} />
                      </TableCell>
                      <TableCell className="whitespace-nowrap">
                        <LimitCell value={tier.max_concurrent_tool_calls} />
                      </TableCell>
                      <TableCell className="whitespace-nowrap">
                        <LimitCell value={tier.max_concurrent_agent_turns} />
                      </TableCell>
                      <TableCell className="border-l border-border whitespace-nowrap">
                        <LimitCell
                          value={tier.max_action_executions_per_workflow}
                        />
                      </TableCell>
                      <TableCell className="border-l border-border whitespace-nowrap">
                        <LimitCell value={tier.api_rate_limit} />
                      </TableCell>
                      <TableCell className="border-l border-border whitespace-nowrap">
                        <TierFeaturesPopover tier={tier} />
                      </TableCell>
                      <TableCell className="p-2 text-right">
                        <div className="flex justify-end">
                          <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                              <Button variant="ghost" className="size-8 p-0">
                                <span className="sr-only">
                                  Open menu for {tier.display_name}
                                </span>
                                <DotsHorizontalIcon className="size-4" />
                              </Button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                              <DropdownMenuItem
                                onClick={() =>
                                  navigator.clipboard.writeText(tier.id)
                                }
                              >
                                Copy ID
                              </DropdownMenuItem>
                              <DropdownMenuItem
                                onSelect={() => setEditTierId(tier.id)}
                              >
                                Edit tier
                              </DropdownMenuItem>
                              <DropdownMenuSeparator />
                              <AlertDialogTrigger asChild>
                                <DropdownMenuItem
                                  className="text-rose-500 focus:text-rose-600"
                                  disabled={tier.is_default}
                                  onClick={() => setSelectedTier(tier)}
                                >
                                  {tier.is_default
                                    ? "Cannot delete default tier"
                                    : "Delete"}
                                </DropdownMenuItem>
                              </AlertDialogTrigger>
                            </DropdownMenuContent>
                          </DropdownMenu>
                        </div>
                      </TableCell>
                    </TableRow>
                  )
                })
              )}
            </TableBody>
          </Table>
        </div>

        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete tier</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete the tier &quot;
              {selectedTier?.display_name}&quot;? This action cannot be undone.
              Organizations assigned to this tier will need to be reassigned.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={handleDeleteTier}>
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {editTierId ? (
        <AdminTierEditDialog
          tierId={editTierId}
          orgCount={
            !orgsUnavailable && orgCountByTierId
              ? (orgCountByTierId.get(editTierId) ?? 0)
              : undefined
          }
          open
          onOpenChange={(isOpen) => {
            if (!isOpen) {
              setEditTierId(null)
            }
          }}
        />
      ) : null}
    </div>
  )
}

function getAriaSort(
  sortKey: TierSortKey,
  sortState: TierSortState
): "ascending" | "descending" | "none" {
  if (sortState?.key !== sortKey) {
    return "none"
  }
  return sortState.direction === "asc" ? "ascending" : "descending"
}

function SortableHeaderButton({
  label,
  sortKey,
  sortState,
  disabled = false,
  onSort,
}: {
  label: string
  sortKey: TierSortKey
  sortState: TierSortState
  disabled?: boolean
  onSort: (key: TierSortKey) => void
}) {
  const isActive = !disabled && sortState?.key === sortKey
  let icon = <CaretSortIcon className="size-3.5 text-muted-foreground/70" />
  let ariaLabel = `Sort by ${label}`
  if (disabled) {
    ariaLabel = `${label}, sorting unavailable until organization counts load`
  } else if (isActive && sortState.direction === "asc") {
    icon = <ArrowUpIcon className="size-3 text-foreground" />
    ariaLabel = `${label}, sorted ascending`
  } else if (isActive && sortState.direction === "desc") {
    icon = <ArrowDownIcon className="size-3 text-foreground" />
    ariaLabel = `${label}, sorted descending`
  }

  return (
    <button
      type="button"
      disabled={disabled}
      aria-label={ariaLabel}
      onClick={() => onSort(sortKey)}
      className="inline-flex items-center gap-1 rounded-sm text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-default disabled:opacity-60 disabled:hover:text-muted-foreground"
    >
      <span>{label}</span>
      {icon}
    </button>
  )
}

function LimitCell({ value }: { value: number | null | undefined }) {
  const isUnlimited = value == null
  return (
    <span
      className={cn(
        "text-xs tabular-nums",
        isUnlimited ? "text-muted-foreground" : "text-foreground"
      )}
    >
      {formatTierLimit(value)}
    </span>
  )
}

function TierFeaturesPopover({ tier }: { tier: TierRead }) {
  const enabled = getEnabledTierEntitlements(tier)
  const totalCount = TIER_ENTITLEMENTS.length

  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="inline-flex items-center rounded-full bg-muted px-2.5 py-0.5 text-xs tabular-nums text-foreground transition-colors hover:bg-muted/80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          aria-label={`${enabled.length} of ${totalCount} features enabled on ${tier.display_name}`}
        >
          {enabled.length} of {totalCount}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" portal className="w-72 p-3">
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2 border-b border-border pb-2">
            <span className="text-xs font-medium">
              {tier.display_name} features
            </span>
            <span className="text-xs tabular-nums text-muted-foreground">
              {enabled.length} of {totalCount}
            </span>
          </div>
          {enabled.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              No features enabled on this tier.
            </p>
          ) : (
            <div className="max-h-64 space-y-2.5 overflow-y-auto pr-1">
              {TIER_ENTITLEMENT_GROUPS.map((group) => {
                const enabledInGroup = group.items.filter(
                  (item) => tier.entitlements[item.key] === true
                )
                if (enabledInGroup.length === 0) {
                  return null
                }
                return (
                  <div key={group.id} className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] font-medium text-muted-foreground">
                      <span>{group.title}</span>
                      <span className="tabular-nums">
                        {enabledInGroup.length} / {group.items.length}
                      </span>
                    </div>
                    <ul className="space-y-0.5 text-xs text-foreground">
                      {enabledInGroup.map((item) => (
                        <li key={item.key}>{item.label}</li>
                      ))}
                    </ul>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </PopoverContent>
    </Popover>
  )
}
