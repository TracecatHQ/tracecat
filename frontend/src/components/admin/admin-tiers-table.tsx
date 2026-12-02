"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { AlertTriangleIcon } from "lucide-react"
import { useMemo, useState } from "react"
import type { TierRead } from "@/client"
import { AdminTierEditDialog } from "@/components/admin/admin-tier-edit-dialog"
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
import { Input } from "@/components/ui/input"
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

/** Props for the admin tiers table. */
export interface AdminTiersTableProps {
  orgCountByTierId?: ReadonlyMap<string, number>
  overrideOrgCountByTierId?: ReadonlyMap<string, number>
  selectedTierId?: string | null
  onSelectTierOrgs?: (tierId: string) => void
}

/** Table listing platform tiers with concurrency limits, org counts, and feature counts. */
export function AdminTiersTable({
  orgCountByTierId,
  overrideOrgCountByTierId,
  selectedTierId,
  onSelectTierOrgs,
}: AdminTiersTableProps) {
  const [filterText, setFilterText] = useState("")
  const [editTierId, setEditTierId] = useState<string | null>(null)
  const [selectedTier, setSelectedTier] = useState<TierRead | null>(null)
  const { tiers, deleteTier } = useAdminTiers()
  const { isFeatureEnabled, hasFeatureData } = useFeatureFlag()

  const showConcurrencyOffBanner =
    hasFeatureData && !isFeatureEnabled("workflow-concurrency-limits")

  const filteredTiers = useMemo(() => {
    const list = tiers ?? []
    const query = filterText.trim().toLowerCase()
    if (!query) {
      return list
    }
    return list.filter((tier) =>
      tier.display_name.toLowerCase().includes(query)
    )
  }, [tiers, filterText])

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
    <div className="space-y-4">
      {showConcurrencyOffBanner ? (
        <Alert variant="warning">
          <AlertTriangleIcon className="size-4" />
          <AlertTitle>
            Concurrency limits are off for this deployment
          </AlertTitle>
          <AlertDescription>
            Values below are saved but not enforced until the{" "}
            <code className="rounded bg-amber-100/80 px-1 py-0.5 font-mono text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
              workflow-concurrency-limits
            </code>{" "}
            flag is on.
          </AlertDescription>
        </Alert>
      ) : null}

      <div className="flex items-center justify-between gap-2">
        <Input
          placeholder="Filter tiers..."
          aria-label="Filter tiers"
          value={filterText}
          onChange={(event) => setFilterText(event.target.value)}
          className="h-8 w-[220px] text-xs focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        />
      </div>

      <AlertDialog
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            setSelectedTier(null)
          }
        }}
      >
        <div className="w-full overflow-hidden rounded-md border border-border">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead rowSpan={2} className="text-xs whitespace-nowrap">
                  Tier
                </TableHead>
                <TableHead rowSpan={2} className="text-xs whitespace-nowrap">
                  Orgs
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
                  className="border-l border-border text-xs whitespace-nowrap"
                >
                  Features
                </TableHead>
                <TableHead rowSpan={2} className="w-10 text-right">
                  <span className="sr-only">Actions</span>
                </TableHead>
              </TableRow>
              <TableRow className="hover:bg-transparent">
                <TableHead className="border-l border-border text-xs whitespace-nowrap">
                  Actions
                </TableHead>
                <TableHead className="text-xs whitespace-nowrap">
                  Tool calls
                </TableHead>
                <TableHead className="text-xs whitespace-nowrap">
                  Agent turns
                </TableHead>
                <TableHead className="border-l border-border text-xs whitespace-nowrap">
                  Actions per run
                </TableHead>
                <TableHead className="border-l border-border text-xs whitespace-nowrap">
                  Requests/s
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredTiers.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={9}
                    className="h-20 text-center text-xs text-muted-foreground"
                  >
                    No tiers match.
                  </TableCell>
                </TableRow>
              ) : (
                filteredTiers.map((tier) => {
                  const orgCount = orgCountByTierId?.get(tier.id) ?? 0
                  const overrideOrgCount =
                    overrideOrgCountByTierId?.get(tier.id) ?? 0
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
                        {onSelectTierOrgs ? (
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
          orgCount={orgCountByTierId?.get(editTierId)}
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
