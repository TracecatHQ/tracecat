import { validateAndNormalizeCidr } from "@/components/webhooks/webhook-form-fields"

describe("validateAndNormalizeCidr", () => {
  it("normalizes IPv4 addresses and CIDRs", () => {
    expect(validateAndNormalizeCidr("192.168.1.1")).toEqual({
      normalized: "192.168.1.1/32",
    })
    expect(validateAndNormalizeCidr("10.0.0.0/8")).toEqual({
      normalized: "10.0.0.0/8",
    })
  })

  it("normalizes IPv6 addresses and CIDRs", () => {
    expect(validateAndNormalizeCidr("2001:0db8::1")).toEqual({
      normalized: "2001:db8::1/128",
    })
    expect(validateAndNormalizeCidr("2001:db8::/32")).toEqual({
      normalized: "2001:db8::/32",
    })
  })

  it("rejects invalid values", () => {
    expect(validateAndNormalizeCidr("not-an-ip")).toEqual({
      error: 'Invalid IP address or CIDR: "not-an-ip"',
    })
    expect(validateAndNormalizeCidr("2001:db8::/129")).toEqual({
      error: 'Invalid IP address or CIDR: "2001:db8::/129"',
    })
  })
})
