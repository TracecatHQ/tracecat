"use client"

import { useEffect, useMemo, useRef, useState } from "react"
import type { OrganizationTierUpdate, TierRead } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { toast } from "@/components/ui/use-toast"
import {
  useAdminOrganization,
  useAdminOrgTier,
  useAdminTiers,
} from "@/hooks/use-admin"
import { useTierLicenseGate } from "@/hooks/use-tier-license-gate"
import { getApiErrorDetail } from "@/lib/errors"
import {
  formatTierLimit,
  parsePositiveInteger,
  TIER_LIMIT_FIELDS,
  type TierLimitKey,
} from "@/lib/tier-limits"
import { cn } from "@/lib/utils"

type OrgOverrideFieldKey = TierLimitKey | "max_concurrent_workflows"

type OrgOverrideRowSpec = {
  key: OrgOverrideFieldKey
  label: string
}

const LEGACY_WORKFLOW_ROW: OrgOverrideRowSpec = {
  key: "max_concurrent_workflows",
  label: "Concurrent workflows (legacy)",
}

const BASE_OVERRIDE_ROWS: readonly OrgOverrideRowSpec[] = TIER_LIMIT_FIELDS.map(
  (field) => ({
    key: field.key,
    label: field.orgLabel,
  })
)

type OverrideDraftMap = Record<OrgOverrideFieldKey, string | null>

function buildInitialOverrides(
  orgTier:
    | Partial<Record<OrgOverrideFieldKey, number | null>>
    | null
    | undefined
): OverrideDraftMap {
  return {
    max_concurrent_actions:
      orgTier?.max_concurrent_actions != null
        ? String(orgTier.max_concurrent_actions)
        : null,
    max_concurrent_tool_calls:
      orgTier?.max_concurrent_tool_calls != null
        ? String(orgTier.max_concurrent_tool_calls)
        : null,
    max_concurrent_agent_turns:
      orgTier?.max_concurrent_agent_turns != null
        ? String(orgTier.max_concurrent_agent_turns)
        : null,
    max_action_executions_per_workflow:
      orgTier?.max_action_executions_per_workflow != null
        ? String(orgTier.max_action_executions_per_workflow)
        : null,
    api_rate_limit:
      orgTier?.api_rate_limit != null ? String(orgTier.api_rate_limit) : null,
    api_burst_capacity:
      orgTier?.api_burst_capacity != null
        ? String(orgTier.api_burst_capacity)
        : null,
    max_concurrent_workflows:
      orgTier?.max_concurrent_workflows != null
        ? String(orgTier.max_concurrent_workflows)
        : null,
  }
}

/** Props for the organization tier and limit overrides dialog. */
export interface AdminOrgTierDialogProps {
  orgId: string
  trigger?: React.ReactNode
  open?: boolean
  onOpenChange?: (open: boolean) => void
}

/** Dialog for assigning an organization's tier and editing per-field limit overrides. */
export function AdminOrgTierDialog({
  orgId,
  trigger,
  open: controlledOpen,
  onOpenChange,
}: AdminOrgTierDialogProps) {
  const [internalOpen, setInternalOpen] = useState(false)
  const isControlled = controlledOpen !== undefined
  const dialogOpen = isControlled ? controlledOpen : internalOpen
  const setDialogOpen = (nextOpen: boolean) => {
    if (!isControlled) {
      setInternalOpen(nextOpen)
    }
    onOpenChange?.(nextOpen)
  }

  const [selectedTierId, setSelectedTierId] = useState<string | null>(null)
  const [overrideDrafts, setOverrideDrafts] = useState<OverrideDraftMap>(() =>
    buildInitialOverrides(null)
  )
  const [validationError, setValidationError] = useState<string | null>(null)

  const initializedOrgRef = useRef<string | null>(null)

  const { organization } = useAdminOrganization(orgId, dialogOpen)
  const {
    orgTier,
    isLoading: orgTierLoading,
    error: orgTierError,
    updateOrgTier,
    updatePending,
  } = useAdminOrgTier(orgId, dialogOpen)
  const {
    tiers,
    isLoading: tiersLoading,
    error: tiersError,
  } = useAdminTiers(true, dialogOpen)

  const isLoading = orgTierLoading || tiersLoading
  const loadError = orgTierError ?? tiersError

  const defaultTier = useMemo(
    () => tiers?.find((tier) => tier.is_default && tier.is_active) ?? null,
    [tiers]
  )

  const initialTierId = orgTier?.tier_id ?? defaultTier?.id ?? null

  useEffect(() => {
    if (!dialogOpen) {
      initializedOrgRef.current = null
      return
    }
    if (isLoading || loadError || initializedOrgRef.current === orgId) {
      return
    }
    initializedOrgRef.current = orgId
    setSelectedTierId(orgTier?.tier_id ?? defaultTier?.id ?? null)
    setOverrideDrafts(buildInitialOverrides(orgTier))
    setValidationError(null)
  }, [dialogOpen, orgId, isLoading, loadError, orgTier, defaultTier?.id])

  const activeTier = useMemo<TierRead | null>(() => {
    if (selectedTierId) {
      const fromList = tiers?.find((tier) => tier.id === selectedTierId)
      if (fromList) {
        return fromList
      }
      if (orgTier?.tier && orgTier.tier.id === selectedTierId) {
        return orgTier.tier
      }
    }
    return orgTier?.tier ?? defaultTier
  }, [selectedTierId, tiers, orgTier?.tier, defaultTier])

  const visibleRows = useMemo(() => {
    if (orgTier?.max_concurrent_workflows != null) {
      return [...BASE_OVERRIDE_ROWS, LEGACY_WORKFLOW_ROW]
    }
    return BASE_OVERRIDE_ROWS
  }, [orgTier?.max_concurrent_workflows])

  const activeOverrideCount = useMemo(() => {
    let count = 0
    for (const row of visibleRows) {
      if (overrideDrafts[row.key] !== null) {
        count += 1
      }
    }
    return count
  }, [visibleRows, overrideDrafts])

  const hasChanges = useMemo(() => {
    if (selectedTierId !== initialTierId) {
      return true
    }
    for (const row of visibleRows) {
      const saved = orgTier?.[row.key] ?? null
      const draft = overrideDrafts[row.key]
      if (draft === null) {
        if (saved !== null) {
          return true
        }
        continue
      }
      const parsed = parsePositiveInteger(draft)
      if (parsed === null || parsed !== saved) {
        return true
      }
    }
    return false
  }, [selectedTierId, initialTierId, visibleRows, orgTier, overrideDrafts])

  function handleStartOverride(key: OrgOverrideFieldKey) {
    const tierDefault = activeTier?.[key]
    setValidationError(null)
    setOverrideDrafts((prev) => ({
      ...prev,
      [key]: tierDefault != null ? String(tierDefault) : "",
    }))
  }

  function handleOverrideChange(key: OrgOverrideFieldKey, raw: string) {
    setValidationError(null)
    setOverrideDrafts((prev) => ({
      ...prev,
      [key]: raw,
    }))
  }

  function handleResetField(key: OrgOverrideFieldKey) {
    setValidationError(null)
    setOverrideDrafts((prev) => ({
      ...prev,
      [key]: null,
    }))
  }

  function handleResetAll() {
    setValidationError(null)
    setOverrideDrafts(buildInitialOverrides(null))
  }

  const isTierChangeBlocked = useTierLicenseGate()

  async function handleSave() {
    if (isTierChangeBlocked()) {
      return
    }
    const payload: OrganizationTierUpdate = {}
    const invalidLabels: string[] = []

    if (
      selectedTierId !== null &&
      (selectedTierId !== orgTier?.tier_id || !orgTier)
    ) {
      payload.tier_id = selectedTierId
    }

    for (const row of visibleRows) {
      const saved = orgTier?.[row.key] ?? null
      const draft = overrideDrafts[row.key]
      if (draft === null) {
        if (saved !== null) {
          payload[row.key] = null
        }
        continue
      }

      const parsed = parsePositiveInteger(draft)
      if (parsed === null) {
        invalidLabels.push(row.label)
        continue
      }
      if (parsed !== saved) {
        payload[row.key] = parsed
      }
    }

    if (invalidLabels.length > 0) {
      setValidationError(
        `Enter a whole number of 1 or more for: ${invalidLabels.join(", ")}.`
      )
      return
    }

    try {
      await updateOrgTier(payload)
      toast({
        title: "Organization limits updated",
        description: "Tier and limit overrides have been saved.",
      })
      setDialogOpen(false)
    } catch (error) {
      console.error("Failed to update organization tier", error)
      toast({
        title: "Failed to update organization limits",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  const tierLabel = activeTier?.display_name ?? "Default"
  let overrideCountSummary = `${activeOverrideCount} overrides on this organization.`
  if (activeOverrideCount === 0) {
    overrideCountSummary = "No overrides on this organization."
  } else if (activeOverrideCount === 1) {
    overrideCountSummary = "1 override on this organization."
  }

  return (
    <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
      {trigger ? <DialogTrigger asChild>{trigger}</DialogTrigger> : null}
      <DialogContent size="lg" className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Tier and limits</DialogTitle>
          <DialogDescription>
            {organization?.name ?? "Organization"} · tier: {tierLabel}
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          {isLoading ? (
            <div className="py-8 text-center text-sm text-muted-foreground">
              Loading...
            </div>
          ) : loadError ? (
            <div
              className="py-8 text-center text-sm text-destructive"
              role="alert"
            >
              Failed to load organization tier settings. Close and try again.
            </div>
          ) : (
            <div className="space-y-5">
              <div className="space-y-2">
                <div>
                  <h4 className="text-xs font-medium">Assigned tier</h4>
                  <p className="text-xs text-muted-foreground">
                    Base limits and features come from the tier unless
                    overridden below.
                  </p>
                </div>
                <Select
                  value={selectedTierId ?? ""}
                  onValueChange={(value) => {
                    setSelectedTierId(value || null)
                    setValidationError(null)
                  }}
                >
                  <SelectTrigger
                    aria-label="Assigned tier"
                    className="h-8 text-xs focus:ring-1 focus:ring-inset focus:ring-ring"
                  >
                    <SelectValue placeholder="Select a tier" />
                  </SelectTrigger>
                  <SelectContent>
                    {tiers?.map((tier: TierRead) => (
                      <SelectItem
                        key={tier.id}
                        value={tier.id}
                        className="text-xs"
                      >
                        <div className="flex items-center gap-2">
                          <span>{tier.display_name}</span>
                          {tier.is_default ? (
                            <span className="text-muted-foreground">
                              (Default)
                            </span>
                          ) : null}
                          {!tier.is_active ? (
                            <span className="text-muted-foreground">
                              (Inactive)
                            </span>
                          ) : null}
                        </div>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-2">
                <div>
                  <h4 className="text-xs font-medium">Limits and overrides</h4>
                  <p className="text-xs text-muted-foreground">
                    Set a per-organization override or reset any field back to
                    its tier value.
                  </p>
                </div>

                <div className="overflow-hidden rounded-md border border-border">
                  <Table>
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="text-xs">Limit</TableHead>
                        <TableHead className="text-xs whitespace-nowrap">
                          Tier ({tierLabel})
                        </TableHead>
                        <TableHead className="text-xs">Override</TableHead>
                        <TableHead className="text-xs">Effective</TableHead>
                        <TableHead className="w-[120px] text-right">
                          <span className="sr-only">Action</span>
                        </TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {visibleRows.map((row) => {
                        const tierValue = activeTier?.[row.key] ?? null
                        const draft = overrideDrafts[row.key]
                        const hasDraft = draft !== null
                        const parsedDraft = hasDraft
                          ? parsePositiveInteger(draft)
                          : null
                        const effectiveValue =
                          parsedDraft !== null ? parsedDraft : tierValue
                        const isInvalidDraft = hasDraft && parsedDraft === null

                        return (
                          <RowMenuTarget key={row.key}>
                            <TableRow>
                              <TableCell className="text-xs font-medium whitespace-nowrap">
                                {row.label}
                              </TableCell>
                              <TableCell
                                className={cn(
                                  "text-xs tabular-nums whitespace-nowrap",
                                  tierValue == null && "text-muted-foreground"
                                )}
                              >
                                {formatTierLimit(tierValue)}
                              </TableCell>
                              <TableCell className="whitespace-nowrap">
                                {hasDraft ? (
                                  <Input
                                    type="number"
                                    min={1}
                                    step={1}
                                    inputMode="numeric"
                                    aria-label={`${row.label} override`}
                                    value={draft}
                                    onChange={(event) =>
                                      handleOverrideChange(
                                        row.key,
                                        event.target.value
                                      )
                                    }
                                    className={cn(
                                      "h-7 w-24 text-xs tabular-nums focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                                      isInvalidDraft
                                        ? "border-destructive"
                                        : "border-blue-500/40 bg-blue-500/5"
                                    )}
                                  />
                                ) : (
                                  <span className="text-xs text-muted-foreground">
                                    none
                                  </span>
                                )}
                              </TableCell>
                              <TableCell className="text-xs font-semibold tabular-nums whitespace-nowrap">
                                {isInvalidDraft ? (
                                  <span className="font-normal text-destructive">
                                    Invalid
                                  </span>
                                ) : (
                                  formatTierLimit(effectiveValue)
                                )}
                              </TableCell>
                              <TableCell className="text-right whitespace-nowrap">
                                <div className="flex items-center justify-end gap-1">
                                  {hasDraft ? (
                                    <Button
                                      type="button"
                                      variant="ghost"
                                      size="sm"
                                      className="h-7 px-2 text-xs"
                                      onClick={() => handleResetField(row.key)}
                                    >
                                      Reset to tier
                                    </Button>
                                  ) : (
                                    <Button
                                      type="button"
                                      variant="outline"
                                      size="sm"
                                      className="h-7 px-2.5 text-xs"
                                      onClick={() =>
                                        handleStartOverride(row.key)
                                      }
                                    >
                                      Override
                                    </Button>
                                  )}
                                  <RowMenu>
                                    <RowMenuButton />
                                    <RowMenuContent align="end">
                                      <RowMenuItem
                                        onSelect={() => {
                                          if (hasDraft)
                                            handleResetField(row.key)
                                          else handleStartOverride(row.key)
                                        }}
                                      >
                                        {hasDraft
                                          ? "Reset to tier"
                                          : "Override"}
                                      </RowMenuItem>
                                    </RowMenuContent>
                                  </RowMenu>
                                </div>
                              </TableCell>
                            </TableRow>
                          </RowMenuTarget>
                        )
                      })}
                    </TableBody>
                  </Table>
                </div>

                {validationError ? (
                  <p className="text-xs text-destructive" role="alert">
                    {validationError}
                  </p>
                ) : null}
              </div>
            </div>
          )}
        </DialogBody>
        <DialogFooter className="h-auto min-h-14 flex-wrap justify-between gap-2 py-2.5 sm:justify-between">
          <div className="flex items-center gap-3">
            <span className="text-xs text-muted-foreground">
              {overrideCountSummary}
            </span>
            {activeOverrideCount > 0 ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={handleResetAll}
                disabled={updatePending}
              >
                Reset all to tier
              </Button>
            ) : null}
          </div>
          <Button
            size="sm"
            onClick={handleSave}
            disabled={
              isLoading || Boolean(loadError) || updatePending || !hasChanges
            }
          >
            {updatePending ? "Saving..." : "Save changes"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
