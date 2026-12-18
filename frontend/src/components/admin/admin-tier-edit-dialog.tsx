"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { Fragment, useEffect, useMemo, useState } from "react"
import { useForm, useWatch } from "react-hook-form"
import { z } from "zod"
import {
  buildTierLimitsFormValue,
  limitEntrySchema,
  serializeTierLimitsFormValue,
  TierEntitlementsFormSection,
  TierLimitsFormSections,
  tierBaseFormSchema,
} from "@/components/admin/tier-form-sections"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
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
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { toast } from "@/components/ui/use-toast"
import { useAdminTier } from "@/hooks/use-admin"
import { useTierLicenseGate } from "@/hooks/use-tier-license-gate"
import { getApiErrorDetail } from "@/lib/errors"
import { withDefaultTierEntitlements } from "@/lib/tier-entitlements"
import {
  computeTierChanges,
  parsePositiveInteger,
  TIER_LIMIT_FIELDS,
  type TierEditableSnapshot,
} from "@/lib/tier-limits"

const editTierFormSchema = tierBaseFormSchema.extend({
  is_active: z.boolean(),
  legacy_max_concurrent_workflows: limitEntrySchema,
})

type EditTierFormValues = z.infer<typeof editTierFormSchema>

/** Props for the admin edit tier dialog. */
export interface AdminTierEditDialogProps {
  tierId: string
  orgCount?: number
  trigger?: React.ReactNode
  open?: boolean
  onOpenChange?: (open: boolean) => void
}

/** Dialog for editing a tier's metadata, grouped resource limits, and entitlements. */
export function AdminTierEditDialog({
  tierId,
  orgCount,
  trigger,
  open: controlledOpen,
  onOpenChange,
}: AdminTierEditDialogProps) {
  const [internalOpen, setInternalOpen] = useState(false)
  const isControlled = controlledOpen !== undefined
  const dialogOpen = isControlled ? controlledOpen : internalOpen
  const setDialogOpen = (nextOpen: boolean) => {
    if (!isControlled) {
      setInternalOpen(nextOpen)
    }
    onOpenChange?.(nextOpen)
  }
  const { tier, isLoading, updateTier, updatePending } = useAdminTier(
    tierId,
    dialogOpen
  )

  const form = useForm<EditTierFormValues>({
    resolver: zodResolver(editTierFormSchema),
    defaultValues: {
      display_name: "",
      sort_order: 0,
      is_default: false,
      is_active: true,
      limits: buildTierLimitsFormValue(),
      legacy_max_concurrent_workflows: { unlimited: true, value: "" },
      entitlements: withDefaultTierEntitlements(),
    },
  })

  const showLegacyWorkflowLimit = tier?.max_concurrent_workflows != null

  useEffect(() => {
    if (tier && dialogOpen) {
      form.reset({
        display_name: tier.display_name,
        sort_order: tier.sort_order,
        is_default: tier.is_default,
        is_active: tier.is_active,
        limits: buildTierLimitsFormValue(tier),
        legacy_max_concurrent_workflows: {
          unlimited: tier.max_concurrent_workflows == null,
          value:
            tier.max_concurrent_workflows == null
              ? ""
              : String(tier.max_concurrent_workflows),
        },
        entitlements: withDefaultTierEntitlements(tier.entitlements),
      })
    }
  }, [tier, form, dialogOpen])

  const watchedValues = useWatch({ control: form.control })

  const initialSnapshot = useMemo<TierEditableSnapshot | null>(() => {
    if (!tier) {
      return null
    }
    return {
      display_name: tier.display_name,
      sort_order: tier.sort_order,
      is_default: tier.is_default,
      is_active: tier.is_active,
      max_concurrent_actions: tier.max_concurrent_actions,
      max_concurrent_tool_calls: tier.max_concurrent_tool_calls,
      max_concurrent_agent_turns: tier.max_concurrent_agent_turns,
      max_action_executions_per_workflow:
        tier.max_action_executions_per_workflow,
      api_rate_limit: tier.api_rate_limit,
      api_burst_capacity: tier.api_burst_capacity,
      ...(tier.max_concurrent_workflows != null
        ? { max_concurrent_workflows: tier.max_concurrent_workflows }
        : {}),
      entitlements: withDefaultTierEntitlements(tier.entitlements),
    }
  }, [tier])

  const hasInvalidLimit = useMemo(() => {
    const limits = watchedValues.limits
    if (!limits) {
      return false
    }
    const anyStandardInvalid = TIER_LIMIT_FIELDS.some((field) => {
      const entry = limits[field.key]
      return (
        entry !== undefined &&
        !entry.unlimited &&
        parsePositiveInteger(entry.value ?? "") === null
      )
    })
    if (anyStandardInvalid) {
      return true
    }
    if (showLegacyWorkflowLimit) {
      const legacy = watchedValues.legacy_max_concurrent_workflows
      if (
        legacy !== undefined &&
        !legacy.unlimited &&
        parsePositiveInteger(legacy.value ?? "") === null
      ) {
        return true
      }
    }
    return false
  }, [
    watchedValues.limits,
    watchedValues.legacy_max_concurrent_workflows,
    showLegacyWorkflowLimit,
  ])

  const changes = useMemo(() => {
    if (!initialSnapshot || !watchedValues.limits || hasInvalidLimit) {
      return []
    }
    const serializedLimits = serializeTierLimitsFormValue(
      watchedValues.limits as EditTierFormValues["limits"]
    )
    const parsedSortOrder = Number(watchedValues.sort_order)
    const legacyEntry = watchedValues.legacy_max_concurrent_workflows
    let serializedLegacyWorkflows: number | null | undefined
    if (showLegacyWorkflowLimit && legacyEntry) {
      serializedLegacyWorkflows = serializeLimitEntry(legacyEntry)
    }
    const currentSnapshot: TierEditableSnapshot = {
      display_name: (watchedValues.display_name ?? "").trim(),
      sort_order: Number.isNaN(parsedSortOrder)
        ? initialSnapshot.sort_order
        : parsedSortOrder,
      is_default: watchedValues.is_default ?? initialSnapshot.is_default,
      is_active: watchedValues.is_active ?? initialSnapshot.is_active,
      ...serializedLimits,
      ...(showLegacyWorkflowLimit
        ? { max_concurrent_workflows: serializedLegacyWorkflows ?? null }
        : {}),
      entitlements: withDefaultTierEntitlements(watchedValues.entitlements),
    }
    return computeTierChanges(initialSnapshot, currentSnapshot)
  }, [initialSnapshot, watchedValues, hasInvalidLimit, showLegacyWorkflowLimit])

  const isTierChangeBlocked = useTierLicenseGate()

  async function onSubmit(values: EditTierFormValues) {
    if (isTierChangeBlocked()) {
      return
    }
    try {
      const limits = serializeTierLimitsFormValue(values.limits)
      let legacyWorkflowsPayload: { max_concurrent_workflows?: number | null } =
        {}
      if (showLegacyWorkflowLimit) {
        legacyWorkflowsPayload = {
          max_concurrent_workflows: serializeLimitEntry(
            values.legacy_max_concurrent_workflows
          ),
        }
      }
      await updateTier({
        display_name: values.display_name,
        max_action_executions_per_workflow:
          limits.max_action_executions_per_workflow,
        max_concurrent_actions: limits.max_concurrent_actions,
        max_concurrent_tool_calls: limits.max_concurrent_tool_calls,
        max_concurrent_agent_turns: limits.max_concurrent_agent_turns,
        api_rate_limit: limits.api_rate_limit,
        api_burst_capacity: limits.api_burst_capacity,
        ...legacyWorkflowsPayload,
        entitlements: values.entitlements,
        is_default: values.is_default,
        is_active: values.is_active,
        sort_order: values.sort_order,
      })
      toast({
        title: "Tier updated",
        description: "Changes have been saved.",
      })
      setDialogOpen(false)
    } catch (error) {
      console.error("Failed to update tier", error)
      toast({
        title: "Failed to update tier",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  const descriptionText = getEditDialogDescription(tier?.display_name, orgCount)

  return (
    <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
      {trigger ? <DialogTrigger asChild>{trigger}</DialogTrigger> : null}
      <DialogContent size="lg" className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Edit tier</DialogTitle>
          <DialogDescription>{descriptionText}</DialogDescription>
        </DialogHeader>
        {isLoading ? (
          <div className="py-8 text-center text-sm text-muted-foreground">
            Loading...
          </div>
        ) : !tier ? (
          <div className="py-8 text-center text-sm text-muted-foreground">
            Tier not found.
          </div>
        ) : (
          <Form {...form}>
            <form
              noValidate
              onSubmit={form.handleSubmit(onSubmit)}
              className="flex min-h-0 flex-1 flex-col"
            >
              <DialogBody>
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <FormField
                    control={form.control}
                    name="display_name"
                    render={({ field }) => (
                      <FormItem className="sm:col-span-2">
                        <FormLabel className="text-xs">Name</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            className="h-8 text-xs focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="sort_order"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel className="text-xs">Sort order</FormLabel>
                        <FormControl>
                          <Input
                            type="number"
                            min={0}
                            {...field}
                            className="h-8 text-xs tabular-nums focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <div className="flex flex-wrap items-center gap-5 sm:pt-6">
                    <FormField
                      control={form.control}
                      name="is_default"
                      render={({ field }) => (
                        <FormItem className="flex items-center gap-2 space-y-0">
                          <FormControl>
                            <Checkbox
                              checked={field.value}
                              onCheckedChange={(checked) =>
                                field.onChange(checked === true)
                              }
                            />
                          </FormControl>
                          <FormLabel className="cursor-pointer text-xs font-normal">
                            Default tier
                          </FormLabel>
                        </FormItem>
                      )}
                    />
                    <FormField
                      control={form.control}
                      name="is_active"
                      render={({ field }) => (
                        <FormItem className="flex items-center gap-2 space-y-0">
                          <FormControl>
                            <Checkbox
                              checked={field.value}
                              onCheckedChange={(checked) =>
                                field.onChange(checked === true)
                              }
                            />
                          </FormControl>
                          <FormLabel className="cursor-pointer text-xs font-normal">
                            Active
                          </FormLabel>
                        </FormItem>
                      )}
                    />
                  </div>
                </div>

                <TierLimitsFormSections
                  control={form.control}
                  idPrefix="edit-tier"
                  showLegacyWorkflowLimit={showLegacyWorkflowLimit}
                />
                <TierEntitlementsFormSection control={form.control} />
              </DialogBody>
              <DialogFooter className="h-auto min-h-14 flex-wrap justify-between gap-3 py-2.5 sm:justify-between">
                <div
                  className="min-w-0 flex-1 text-xs text-muted-foreground"
                  aria-live="polite"
                >
                  {renderEditFooterStatus(changes, hasInvalidLimit, orgCount)}
                </div>
                <Button
                  size="sm"
                  type="submit"
                  disabled={
                    updatePending || (changes.length === 0 && !hasInvalidLimit)
                  }
                >
                  {updatePending ? "Saving..." : "Save changes"}
                </Button>
              </DialogFooter>
            </form>
          </Form>
        )}
      </DialogContent>
    </Dialog>
  )
}

function serializeLimitEntry(entry: {
  unlimited?: boolean
  value?: string
}): number | null {
  if (entry.unlimited) {
    return null
  }
  return parsePositiveInteger(entry.value ?? "")
}

function renderEditFooterStatus(
  changes: ReturnType<typeof computeTierChanges>,
  hasInvalidLimit: boolean,
  orgCount: number | undefined
): React.ReactNode {
  if (hasInvalidLimit) {
    return "Enter a whole number of 1 or more for each limited field."
  }
  if (changes.length === 0) {
    return "No changes."
  }
  return (
    <span className="leading-relaxed">
      {changes.map((change, index) => (
        <Fragment key={change.key}>
          {index > 0 ? " · " : null}
          <span>
            {change.label}:{" "}
            <del className="text-muted-foreground/70">{change.from}</del> →{" "}
            <strong className="font-medium text-foreground">{change.to}</strong>
          </span>
        </Fragment>
      ))}
      {orgCount !== undefined && orgCount > 0 ? (
        <span>
          {" "}
          · applies to {orgCount}{" "}
          {orgCount === 1 ? "organization" : "organizations"}
        </span>
      ) : null}
    </span>
  )
}

function getEditDialogDescription(
  tierName: string | undefined,
  orgCount: number | undefined
): string {
  if (!tierName) {
    return "Update tier limits and features."
  }
  if (orgCount === undefined) {
    return tierName
  }
  const noun = orgCount === 1 ? "organization" : "organizations"
  return `${tierName} · ${orgCount} ${noun}`
}
