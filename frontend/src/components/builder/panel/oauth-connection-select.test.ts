import {
  graphTokenConflict,
  resolveActionInput,
} from "@/components/builder/panel/oauth-connection-select"

function pick(
  provider_id: string,
  grant_type: "authorization_code" | "client_credentials"
) {
  return { provider_id, grant_type }
}

describe("resolveActionInput", () => {
  const properties = { auth_mode: { default: "application" } }

  it("uses the set input over the template default", () => {
    expect(
      resolveActionInput(properties, { auth_mode: "delegated" }, "auth_mode")
    ).toBe("delegated")
    expect(resolveActionInput(properties, {}, "auth_mode")).toBe("application")
  })

  it("is undefined for a missing input or a non-string value", () => {
    expect(
      resolveActionInput({}, { auth_mode: "delegated" }, "auth_mode")
    ).toBeUndefined()
    expect(
      resolveActionInput(properties, { auth_mode: 1 }, "auth_mode")
    ).toBeUndefined()
  })
})

describe("graphTokenConflict", () => {
  const outlookUser = pick("microsoft_outlook", "authorization_code")
  const outlookService = pick("microsoft_outlook", "client_credentials")

  it("warns when auth_mode excludes the picked grant", () => {
    expect(
      graphTokenConflict(outlookUser, { authMode: "application" })
    ).toContain("Set auth_mode to delegated or auto")
    expect(
      graphTokenConflict(outlookService, { authMode: "delegated" })
    ).toContain("Set auth_mode to application or auto")
  })

  it("warns when oauth_provider excludes the picked provider", () => {
    expect(
      graphTokenConflict(outlookService, { oauthProvider: "microsoft_graph" })
    ).toContain("Set oauth_provider to microsoft_outlook")
    expect(
      graphTokenConflict(outlookService, {
        oauthProvider: "microsoft_graph_security",
      })
    ).toContain("Set oauth_provider to microsoft_outlook")
  })

  it("stays quiet when the filters admit the pick", () => {
    const graphService = pick("microsoft_graph", "client_credentials")
    expect(
      graphTokenConflict(outlookService, {
        authMode: "application",
        oauthProvider: "microsoft_outlook",
      })
    ).toBeNull()
    expect(
      graphTokenConflict(graphService, { oauthProvider: "microsoft_outlook" })
    ).toBeNull()
    expect(graphTokenConflict(outlookUser, { authMode: "auto" })).toBeNull()
    expect(
      graphTokenConflict(outlookUser, { authMode: "${{ inputs.mode }}" })
    ).toBeNull()
    expect(
      graphTokenConflict(undefined, { authMode: "application" })
    ).toBeNull()
    expect(graphTokenConflict(outlookUser, {})).toBeNull()
    expect(
      graphTokenConflict(pick("slack", "client_credentials"), {
        oauthProvider: "microsoft_graph",
      })
    ).toBeNull()
  })
})
