"use client"

import { ChevronDown } from "lucide-react"
import { useState } from "react"
import {
  type FieldPathByValue,
  useFormContext,
  useWatch,
} from "react-hook-form"
import { z } from "zod"
import type {
  AgentCatalogCustomerLongContextRates,
  AgentCatalogCustomerRates,
} from "@/client"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"

// The form takes USD per 1M tokens; the API takes USD per token, at most 1.
const TOKENS_PER_RATE_UNIT = 1_000_000

type RateKey = Exclude<keyof AgentCatalogCustomerRates, "long_context">

const CUSTOMER_RATE_FIELDS = [
  { key: "input_cost_per_token", label: "Input", hasListPrice: true },
  { key: "output_cost_per_token", label: "Output", hasListPrice: true },
  { key: "cache_read_input_token_cost", label: "Cache read" },
  { key: "cache_creation_input_token_cost", label: "Cache write" },
] as const satisfies readonly {
  key: RateKey
  label: string
  hasListPrice?: true
}[]

function mapRateFields<T>(fn: (key: RateKey) => T): Record<RateKey, T> {
  return Object.fromEntries(
    CUSTOMER_RATE_FIELDS.map(({ key }) => [key, fn(key)])
  ) as Record<RateKey, T>
}

function hasAnyRate(rates: Record<RateKey, string>): boolean {
  return CUSTOMER_RATE_FIELDS.some(({ key }) => rates[key])
}

function validateRateRanges(
  rates: Record<RateKey, string>,
  ctx: z.RefinementCtx,
  path: string[] = []
): void {
  for (const { key } of CUSTOMER_RATE_FIELDS) {
    const rate = Number(rates[key])
    if (
      rates[key] &&
      (!Number.isFinite(rate) || rate < 0 || rate > TOKENS_PER_RATE_UNIT)
    ) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "Enter a number from 0 to 1,000,000.",
        path: [...path, key],
      })
    }
  }
}

/** Negotiated rates as entered, in USD per 1M tokens; all blank means none. */
export const customerRatesFormSchema = z
  .object({
    ...mapRateFields(() => z.string().trim()),
    long_context: z.object(mapRateFields(() => z.string().trim())),
  })
  .superRefine(({ long_context, ...rates }, ctx) => {
    validateRateRanges(rates, ctx)
    validateRateRanges(long_context, ctx, ["long_context"])
    if (!hasAnyRate(rates) && !hasAnyRate(long_context)) {
      return
    }
    for (const key of [
      "input_cost_per_token",
      "output_cost_per_token",
    ] as const) {
      if (!rates[key]) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "Input and output rates are both required.",
          path: [key],
        })
      }
    }
  })

/** Form values of `CustomerRatesFields`. */
export type CustomerRatesFormValues = z.infer<typeof customerRatesFormSchema>

function ratePerUnit(perToken: number | null | undefined): string {
  return typeof perToken === "number"
    ? String(Number((perToken * TOKENS_PER_RATE_UNIT).toPrecision(12)))
    : ""
}

function ratePerToken(perUnit: string): number | null {
  return perUnit ? Number(perUnit) / TOKENS_PER_RATE_UNIT : null
}

/**
 * Form values for stored API rates, blank when unset. Tier rates load only
 * while the list price has a tier, since pricing ignores them otherwise.
 */
export function customerRatesFormDefaults(
  rates: AgentCatalogCustomerRates | null | undefined,
  listThresholdTokens: number | null | undefined
): CustomerRatesFormValues {
  const tier = listThresholdTokens ? rates?.long_context : null
  return {
    ...mapRateFields((key) => ratePerUnit(rates?.[key])),
    long_context: mapRateFields((key) => ratePerUnit(tier?.[key])),
  }
}

function longContextPayload(
  values: CustomerRatesFormValues["long_context"]
): AgentCatalogCustomerLongContextRates | null {
  return hasAnyRate(values)
    ? mapRateFields((key) => ratePerToken(values[key]))
    : null
}

/** Convert the form's per-1M-token rates into API rates; null when blank. */
export function customerRatesPayload(
  values: CustomerRatesFormValues
): AgentCatalogCustomerRates | null {
  const { input_cost_per_token, output_cost_per_token, ...cacheRates } =
    mapRateFields((key) => ratePerToken(values[key]))
  if (input_cost_per_token === null || output_cost_per_token === null) {
    return null
  }
  return {
    input_cost_per_token,
    output_cost_per_token,
    ...cacheRates,
    long_context: longContextPayload(values.long_context),
  }
}

type CustomerRatesForm = { customer_rates: CustomerRatesFormValues }

function CustomerRateInput({
  name,
  label,
  placeholder,
}: {
  name: FieldPathByValue<CustomerRatesForm, string>
  label: string
  placeholder: string
}) {
  const { control } = useFormContext<CustomerRatesForm>()
  return (
    <FormField
      control={control}
      name={name}
      render={({ field }) => (
        <FormItem>
          <FormLabel>{label}</FormLabel>
          <FormControl>
            <Input
              {...field}
              value={field.value ?? ""}
              inputMode="decimal"
              placeholder={placeholder}
            />
          </FormControl>
          <FormMessage />
        </FormItem>
      )}
    />
  )
}

const RATES_COPY = {
  listed: {
    description:
      "USD per 1M tokens. Leave blank to use list prices, which do not reflect discounts or provisioned throughput. A blank cache rate uses the list cache rate, or your input rate when there is none.",
    blankRate: "List price",
  },
  unlisted: {
    description:
      "USD per 1M tokens. This model has no list price, so only these rates price its calls. A blank cache rate uses your input rate.",
    blankRate: "Not priced",
  },
} as const

/**
 * Negotiated rate inputs for a form whose values hold `customer_rates`. Tier
 * rates show only when the list price has a tier, whose threshold they keep.
 */
export function CustomerRatesFields({
  hasListRates,
  listThresholdTokens,
}: {
  hasListRates: boolean
  listThresholdTokens: number | null | undefined
}) {
  const tier = useWatch<CustomerRatesForm, "customer_rates.long_context">({
    name: "customer_rates.long_context",
  })
  const [expanded, setExpanded] = useState(false)
  // Once a tier rate is entered, the tier fields stay open.
  const tierOpen = Object.values(tier ?? {}).some(Boolean) || expanded
  const copy = hasListRates ? RATES_COPY.listed : RATES_COPY.unlisted
  return (
    <div className="space-y-2">
      <div className="space-y-1">
        <p className="text-sm font-medium">Negotiated rates</p>
        <p className="text-sm text-muted-foreground">{copy.description}</p>
      </div>
      <div className="grid grid-cols-2 gap-3">
        {CUSTOMER_RATE_FIELDS.map((field) => (
          <CustomerRateInput
            key={field.key}
            name={`customer_rates.${field.key}`}
            label={field.label}
            placeholder={"hasListPrice" in field ? copy.blankRate : "Default"}
          />
        ))}
      </div>
      {listThresholdTokens ? (
        <Collapsible open={tierOpen} onOpenChange={setExpanded}>
          <CollapsibleTrigger className="flex items-center gap-1 pt-2 text-sm font-medium [&[data-state=open]>svg]:rotate-180">
            <ChevronDown className="size-4 transition-transform duration-200" />
            Long-context rates
          </CollapsibleTrigger>
          <CollapsibleContent className="space-y-2">
            <p className="pt-1 text-sm text-muted-foreground">
              Price a whole call at these rates when its input, cache included,
              exceeds the list threshold of{" "}
              {listThresholdTokens.toLocaleString()} tokens. A blank rate uses
              the list long-context rate.
            </p>
            <div className="grid grid-cols-2 gap-3">
              {CUSTOMER_RATE_FIELDS.map(({ key, label }) => (
                <CustomerRateInput
                  key={key}
                  name={`customer_rates.long_context.${key}`}
                  label={label}
                  placeholder="List price"
                />
              ))}
            </div>
          </CollapsibleContent>
        </Collapsible>
      ) : null}
    </div>
  )
}
