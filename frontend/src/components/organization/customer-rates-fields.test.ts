import type { AgentCatalogCustomerRates } from "@/client"
import {
  customerRatesFormDefaults,
  customerRatesFormSchema,
  customerRatesPayload,
} from "@/components/organization/customer-rates-fields"

const RATES: AgentCatalogCustomerRates = {
  input_cost_per_token: 0.000003,
  output_cost_per_token: 0.000015,
  cache_read_input_token_cost: null,
  cache_creation_input_token_cost: null,
  long_context: {
    input_cost_per_token: 0.000006,
    output_cost_per_token: null,
    cache_read_input_token_cost: 0.0000006,
    cache_creation_input_token_cost: null,
  },
}

describe("customer rates form", () => {
  it("round-trips long-context rates through the form", () => {
    const values = customerRatesFormDefaults(RATES, 200000)

    expect(values.long_context.input_cost_per_token).toBe("6")
    expect(customerRatesPayload(values)).toEqual(RATES)
  })

  it("drops stored long-context rates once the list tier is gone", () => {
    const values = customerRatesFormDefaults(RATES, null)

    expect(customerRatesPayload(values)?.long_context).toBeNull()
  })

  it("requires base input and output rates alongside long-context rates", () => {
    const values = customerRatesFormDefaults(null, 200000)
    values.long_context.output_cost_per_token = "20"

    const result = customerRatesFormSchema.safeParse(values)

    expect(result.error?.issues.map((issue) => issue.path.join("."))).toEqual([
      "input_cost_per_token",
      "output_cost_per_token",
    ])
  })
})
