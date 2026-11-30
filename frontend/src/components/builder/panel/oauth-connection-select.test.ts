import {
  authModeConflict,
  resolveAuthMode,
} from "@/components/builder/panel/oauth-connection-select"

const delegated = {
  provider_id: "microsoft_outlook",
  grant_type: "authorization_code" as const,
}
const service = {
  provider_id: "microsoft_outlook",
  grant_type: "client_credentials" as const,
}

describe("resolveAuthMode", () => {
  const properties = { auth_mode: { default: "application" } }

  it("uses the set input over the template default", () => {
    expect(resolveAuthMode(properties, { auth_mode: "delegated" })).toBe(
      "delegated"
    )
    expect(resolveAuthMode(properties, {})).toBe("application")
  })

  it("is undefined for actions without auth_mode", () => {
    expect(resolveAuthMode({}, { auth_mode: "delegated" })).toBeUndefined()
  })
})

describe("authModeConflict", () => {
  it("warns when auth_mode excludes the picked grant", () => {
    expect(authModeConflict("application", delegated)).toContain(
      "Set auth_mode to delegated or auto"
    )
    expect(authModeConflict("delegated", service)).toContain(
      "Set auth_mode to application or auto"
    )
  })

  it("stays quiet on a match, auto, an expression, or no pick", () => {
    expect(authModeConflict("application", service)).toBeNull()
    expect(authModeConflict("auto", delegated)).toBeNull()
    expect(authModeConflict("${{ inputs.mode }}", delegated)).toBeNull()
    expect(authModeConflict("application", undefined)).toBeNull()
    expect(authModeConflict(undefined, delegated)).toBeNull()
  })
})
