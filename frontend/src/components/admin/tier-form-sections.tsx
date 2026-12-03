"use client"

import type { Control, FieldPath } from "react-hook-form"
import { useWatch } from "react-hook-form"
import { z } from "zod"
import { Checkbox } from "@/components/ui/checkbox"
import {
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import {
  TIER_ENTITLEMENT_GROUPS,
  TIER_ENTITLEMENTS,
  tierEntitlementsSchema,
} from "@/lib/tier-entitlements"
import {
  parsePositiveInteger,
  TIER_LIMIT_FIELDS,
  TIER_LIMIT_GROUPS,
  type TierLimitKey,
} from "@/lib/tier-limits"

/** Zod schema for one numeric limit entry with an explicit Unlimited switch. */
export const limitEntrySchema = z
  .object({
    unlimited: z.boolean(),
    value: z.string(),
  })
  .superRefine((entry, ctx) => {
    if (entry.unlimited) {
      return
    }
    if (parsePositiveInteger(entry.value) === null) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "Enter a whole number of 1 or more, or enable Unlimited.",
      })
    }
  })

/** Zod schema for the grouped tier limit inputs. */
export const tierLimitsFormSchema = z.object({
  max_concurrent_actions: limitEntrySchema,
  max_concurrent_tool_calls: limitEntrySchema,
  max_concurrent_agent_turns: limitEntrySchema,
  max_action_executions_per_workflow: limitEntrySchema,
  api_rate_limit: limitEntrySchema,
  api_burst_capacity: limitEntrySchema,
})

/** Form state for one numeric tier limit with an explicit Unlimited switch. */
export type TierLimitEntryValue = z.infer<typeof limitEntrySchema>

/** Form state for all editable tier limits. */
export type TierLimitsFormValue = z.infer<typeof tierLimitsFormSchema>

/** Shared base form schema for creating and editing a tier. */
export const tierBaseFormSchema = z.object({
  display_name: z
    .string()
    .trim()
    .min(1, "Name is required")
    .max(50, "Name is too long"),
  sort_order: z.coerce.number().int().min(0),
  is_default: z.boolean(),
  limits: tierLimitsFormSchema,
  entitlements: tierEntitlementsSchema,
})

/** Form shape required by the shared tier limit and entitlement sections. */
export interface TierSectionsFormValues {
  limits: TierLimitsFormValue
  entitlements: Record<string, boolean>
}

/** Build form defaults for all tier limit fields from optional API values. */
export function buildTierLimitsFormValue(
  source?: Partial<Record<TierLimitKey, number | null>> | null
): TierLimitsFormValue {
  const result = {} as TierLimitsFormValue
  for (const field of TIER_LIMIT_FIELDS) {
    const raw = source?.[field.key]
    result[field.key] = {
      unlimited: raw == null,
      value: raw == null ? "" : String(raw),
    }
  }
  return result
}

/** Convert tier limit form state into nullable positive integers for the API. */
export function serializeTierLimitsFormValue(
  limits: TierLimitsFormValue
): Record<TierLimitKey, number | null> {
  const result = {} as Record<TierLimitKey, number | null>
  for (const field of TIER_LIMIT_FIELDS) {
    const entry = limits[field.key]
    result[field.key] = entry.unlimited
      ? null
      : parsePositiveInteger(entry.value)
  }
  return result
}

/** Grouped tier limit sections with explicit Unlimited switches. */
export function TierLimitsFormSections<
  TFormValues extends TierSectionsFormValues,
>({
  control,
  idPrefix,
  showLegacyWorkflowLimit = false,
}: {
  control: Control<TFormValues>
  idPrefix: string
  showLegacyWorkflowLimit?: boolean
}) {
  return (
    <>
      {TIER_LIMIT_GROUPS.map((group) => (
        <section key={group.id} className="space-y-3 border-t pt-4">
          <div className="space-y-0.5">
            <h4 className="text-sm font-medium">{group.title}</h4>
            <p className="text-xs text-muted-foreground">{group.description}</p>
          </div>
          <div className="space-y-2.5">
            {group.fields.map((field) => (
              <TierLimitFieldRow
                key={field.key}
                control={control}
                name={`limits.${field.key}` as FieldPath<TFormValues>}
                inputId={`${idPrefix}-${field.key}`}
                switchId={`${idPrefix}-${field.key}-unlimited`}
                label={field.label}
                description={field.description}
                inputAriaLabel={field.inputAriaLabel}
              />
            ))}
            {group.id === "concurrency" && showLegacyWorkflowLimit ? (
              <TierLimitFieldRow
                control={control}
                name={
                  "legacy_max_concurrent_workflows" as FieldPath<TFormValues>
                }
                inputId={`${idPrefix}-max_concurrent_workflows`}
                switchId={`${idPrefix}-max_concurrent_workflows-unlimited`}
                label="Workflows (legacy)"
                description="Legacy workflow cap retained from earlier configuration. Set Unlimited to clear."
                inputAriaLabel="Concurrent workflows (legacy)"
              />
            ) : null}
          </div>
        </section>
      ))}
    </>
  )
}

function TierLimitFieldRow<TFormValues extends TierSectionsFormValues>({
  control,
  name,
  inputId,
  switchId,
  label,
  description,
  inputAriaLabel,
}: {
  control: Control<TFormValues>
  name: FieldPath<TFormValues>
  inputId: string
  switchId: string
  label: string
  description: string
  inputAriaLabel: string
}) {
  return (
    <FormField
      control={control}
      name={name}
      render={({ field: rhfField }) => {
        const entry = rhfField.value as TierLimitEntryValue
        return (
          <FormItem className="space-y-1">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-[minmax(0,1fr)_116px_104px] sm:items-center sm:gap-3">
              <div className="min-w-0">
                <FormLabel htmlFor={inputId} className="text-xs font-medium">
                  {label}
                </FormLabel>
                <FormDescription className="text-xs">
                  {description}
                </FormDescription>
              </div>
              <FormControl>
                <Input
                  id={inputId}
                  type="number"
                  min={1}
                  step={1}
                  inputMode="numeric"
                  aria-label={inputAriaLabel}
                  disabled={entry.unlimited}
                  placeholder={entry.unlimited ? "Unlimited" : ""}
                  value={entry.unlimited ? "" : entry.value}
                  className="h-8 text-xs tabular-nums focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                  onChange={(event) => {
                    rhfField.onChange({
                      unlimited: false,
                      value: event.target.value,
                    })
                  }}
                  onBlur={rhfField.onBlur}
                />
              </FormControl>
              <div className="flex items-center gap-2">
                <Switch
                  id={switchId}
                  size="sm"
                  checked={entry.unlimited}
                  aria-label={`Unlimited ${label.toLowerCase()}`}
                  onCheckedChange={(checked) => {
                    rhfField.onChange({
                      unlimited: checked,
                      value: entry.value,
                    })
                  }}
                />
                <Label
                  htmlFor={switchId}
                  className="cursor-pointer text-xs font-normal text-muted-foreground"
                >
                  Unlimited
                </Label>
              </div>
            </div>
            <FormMessage className="text-xs" />
          </FormItem>
        )
      }}
    />
  )
}

/** Feature entitlements grouped by product area with per-group enabled counts. */
export function TierEntitlementsFormSection<
  TFormValues extends TierSectionsFormValues,
>({ control }: { control: Control<TFormValues> }) {
  const watchedEntitlements = useWatch({
    control,
    name: "entitlements" as FieldPath<TFormValues>,
  }) as Record<string, boolean> | undefined

  const totalCount = TIER_ENTITLEMENTS.length
  let enabledTotal = 0
  if (watchedEntitlements) {
    for (const entitlement of TIER_ENTITLEMENTS) {
      if (watchedEntitlements[entitlement.key] === true) {
        enabledTotal += 1
      }
    }
  }

  return (
    <section className="space-y-3 border-t pt-4">
      <div className="space-y-0.5">
        <h4 className="text-sm font-medium">Features</h4>
        <p className="text-xs text-muted-foreground">
          {enabledTotal} of {totalCount} on. Grouped by area.
        </p>
      </div>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {TIER_ENTITLEMENT_GROUPS.map((group) => {
          const groupEnabledCount = group.items.filter(
            (item) => watchedEntitlements?.[item.key] === true
          ).length

          return (
            <div
              key={group.id}
              className="rounded-md border border-border p-3 space-y-2"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium">{group.title}</span>
                <span className="text-xs tabular-nums text-muted-foreground">
                  {groupEnabledCount} / {group.items.length}
                </span>
              </div>
              <div className="space-y-1.5">
                {group.items.map((entitlement) => (
                  <FormField
                    key={entitlement.key}
                    control={control}
                    name={
                      `entitlements.${entitlement.key}` as FieldPath<TFormValues>
                    }
                    render={({ field }) => (
                      <FormItem className="flex items-center gap-2 space-y-0">
                        <FormControl>
                          <Checkbox
                            checked={field.value === true}
                            onCheckedChange={(checked) =>
                              field.onChange(checked === true)
                            }
                          />
                        </FormControl>
                        <FormLabel
                          className="cursor-pointer text-xs font-normal leading-snug"
                          title={entitlement.description}
                        >
                          {entitlement.label}
                        </FormLabel>
                      </FormItem>
                    )}
                  />
                ))}
              </div>
            </div>
          )
        })}
      </div>
    </section>
  )
}
