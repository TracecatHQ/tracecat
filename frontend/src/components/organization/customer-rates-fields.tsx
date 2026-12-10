"use client"

import { useFormContext, useWatch } from "react-hook-form"
import { z } from "zod"
import type { AgentCatalogTokenRates } from "@/client"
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

type RateKey = keyof AgentCatalogTokenRates

const CUSTOMER_RATE_FIELDS = [
  { key: "input_cost_per_token", label: "Input", required: true },
  { key: "output_cost_per_token", label: "Output", required: true },
  { key: "cache_read_input_token_cost", label: "Cache read", required: false },
  {
    key: "cache_creation_input_token_cost",
    label: "Cache write",
    required: false,
  },
] as const satisfies readonly {
  key: RateKey
  label: string
  required: boolean
}[]

function ratePlaceholder(required: boolean, anyRateFilled: boolean): string {
  if (!required) {
    return "Default"
  }
  return anyRateFilled ? "Required" : "List price"
}

function mapRateFields<T>(fn: (key: RateKey) => T): Record<RateKey, T> {
  return {
    input_cost_per_token: fn("input_cost_per_token"),
    output_cost_per_token: fn("output_cost_per_token"),
    cache_read_input_token_cost: fn("cache_read_input_token_cost"),
    cache_creation_input_token_cost: fn("cache_creation_input_token_cost"),
  }
}

/** Negotiated rates as entered, in USD per 1M tokens; all blank means none. */
export const customerRatesFormSchema = z
  .object(mapRateFields(() => z.string().trim()))
  .superRefine((rates, ctx) => {
    const filled = CUSTOMER_RATE_FIELDS.filter(({ key }) => rates[key])
    for (const { key } of filled) {
      const rate = Number(rates[key])
      if (!Number.isFinite(rate) || rate < 0 || rate > TOKENS_PER_RATE_UNIT) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "Enter a number from 0 to 1,000,000.",
          path: [key],
        })
      }
    }
    if (filled.length === 0) {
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

/** Form values for stored API rates, blank when unset. */
export function customerRatesFormDefaults(
  rates: AgentCatalogTokenRates | null | undefined
): CustomerRatesFormValues {
  return mapRateFields((key) => ratePerUnit(rates?.[key]))
}

/** Convert the form's per-1M-token rates into API rates; null when blank. */
export function customerRatesPayload(
  values: CustomerRatesFormValues
): AgentCatalogTokenRates | null {
  const { input_cost_per_token, output_cost_per_token, ...cacheRates } =
    mapRateFields((key) => ratePerToken(values[key]))
  if (input_cost_per_token === null || output_cost_per_token === null) {
    return null
  }
  return { input_cost_per_token, output_cost_per_token, ...cacheRates }
}

/** Negotiated rate inputs for a form whose values hold `customer_rates`. */
export function CustomerRatesFields() {
  const { control } = useFormContext<{
    customer_rates: CustomerRatesFormValues
  }>()
  const rates = useWatch({ control, name: "customer_rates" })
  const anyRateFilled = Object.values(rates).some((rate) => rate.trim() !== "")
  return (
    <div className="space-y-2">
      <div className="space-y-1">
        <p className="text-sm font-medium">Negotiated rates</p>
        <p className="text-sm text-muted-foreground">
          USD per 1M tokens. Leave blank to use list prices, which do not
          reflect discounts or provisioned throughput. A blank cache rate uses
          the list cache rate, or your input rate when there is none.
        </p>
      </div>
      <div className="grid grid-cols-2 gap-3">
        {CUSTOMER_RATE_FIELDS.map(({ key, label, required }) => (
          <FormField
            key={key}
            control={control}
            name={`customer_rates.${key}`}
            render={({ field }) => (
              <FormItem>
                <FormLabel>{label}</FormLabel>
                <FormControl>
                  <Input
                    {...field}
                    value={field.value ?? ""}
                    inputMode="decimal"
                    placeholder={ratePlaceholder(required, anyRateFilled)}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        ))}
      </div>
    </div>
  )
}
