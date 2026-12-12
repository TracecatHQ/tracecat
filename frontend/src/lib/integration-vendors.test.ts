import type {
  MCPIntegrationRead,
  PlatformMCPCatalogRead,
  ProviderReadMinimal,
  SecretDefinition,
} from "@/client"
import {
  buildIntegrationVendors,
  CUSTOM_VENDOR_ID,
  findVendorByProviderId,
  isVendorConnected,
  normalizeVendorKey,
  vendorAuthKinds,
  vendorConnections,
  vendorMatchesSearch,
} from "@/lib/integration-vendors"

function definition(name: string): SecretDefinition {
  return {
    name,
    keys: ["API_KEY"],
    optional_keys: null,
    secret_type: "custom",
    actions: [],
    action_count: 0,
  }
}

function provider(
  id: string,
  name: string,
  status: ProviderReadMinimal["integration_status"] = "not_configured"
): ProviderReadMinimal {
  return {
    id,
    name,
    description: "",
    requires_config: false,
    integration_status: status,
    enabled: true,
    grant_type: "authorization_code",
  }
}

function catalogEntry(
  slug: string,
  name: string,
  state: PlatformMCPCatalogRead["state"] = "not_configured",
  mcpIntegrationId: string | null = null
): PlatformMCPCatalogRead {
  return {
    id: slug,
    slug,
    name,
    description: "",
    category: "Cloud",
    status: "available",
    state,
    mcp_integration_id: mcpIntegrationId,
  } as PlatformMCPCatalogRead
}

function workspaceServer(id: string): MCPIntegrationRead {
  return {
    id,
    workspace_id: "workspace-1",
    name: "Internal tools",
    description: null,
    slug: "internal-tools",
    server_type: "http",
    auth_type: "NONE",
    state: "connected",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  } as MCPIntegrationRead
}

const EMPTY = {
  secretDefinitions: [],
  secrets: [],
  providers: [],
  mcpCatalog: [],
  workspaceMcpServers: [],
}

describe("normalizeVendorKey", () => {
  it("normalizes slugs, provider IDs and credential names alike", () => {
    expect(normalizeVendorKey("sentry-mcp")).toBe("sentry")
    expect(normalizeVendorKey("sentry_mcp")).toBe("sentry")
    expect(normalizeVendorKey("incident-io-mcp")).toBe("incident_io")
    expect(normalizeVendorKey("Slack")).toBe("slack")
  })
})

describe("buildIntegrationVendors", () => {
  it("merges a vendor's credential, OAuth provider and MCP server", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      secretDefinitions: [definition("slack")],
      secrets: [
        { name: "slack", environment: "default" },
        { name: "slack", environment: "staging" },
      ],
      providers: [provider("slack", "Slack", "connected")],
      mcpCatalog: [catalogEntry("slack-mcp", "Slack")],
    })

    const slack = vendors.find((vendor) => vendor.id === "slack")
    expect(slack).toBeDefined()
    if (!slack) return
    expect(slack.name).toBe("Slack")
    expect(vendorAuthKinds(slack)).toEqual(["api", "oauth", "mcp"])
    expect(slack.credentials[0].environments).toEqual(["default", "staging"])
    expect(vendorConnections(slack)).toEqual({
      credentialEnvironments: 2,
      oauthConnected: 1,
      mcpConnected: 0,
    })
    expect(isVendorConnected(slack)).toBe(true)
  })

  it("groups a vendor's products under the vendor", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      secretDefinitions: [definition("splunk"), definition("splunk_hec")],
      providers: [
        provider("microsoft_teams_ac", "Microsoft Teams (Delegated)"),
        provider("azure_log_analytics_cc", "Azure Log Analytics (Service)"),
      ],
      mcpCatalog: [
        catalogEntry("microsoft-sentinel-mcp", "Microsoft Sentinel"),
        catalogEntry("gmail-mcp", "Gmail"),
        catalogEntry("google-drive-mcp", "Google Drive"),
      ],
    })

    const byId = new Map(vendors.map((vendor) => [vendor.id, vendor]))
    expect(byId.get("splunk")?.credentials).toHaveLength(2)
    expect(byId.has("splunk_hec")).toBe(false)
    expect(byId.get("microsoft")?.oauthProviders).toHaveLength(2)
    expect(byId.get("microsoft")?.mcpServers).toHaveLength(1)
    expect(byId.get("google")?.mcpServers).toHaveLength(2)
  })

  it("does not merge vendors whose names only share leading letters", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      secretDefinitions: [definition("sentry"), definition("sentinel_one")],
      mcpCatalog: [catalogEntry("panther-mcp", "Panther")],
      providers: [provider("pan_cortex", "Cortex")],
    })

    const ids = vendors.map((vendor) => vendor.id)
    expect(ids).toEqual(
      expect.arrayContaining([
        "sentry",
        "sentinel_one",
        "panther",
        "palo_alto_networks",
      ])
    )
  })

  it("keeps MCP providers out of the OAuth list", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      providers: [provider("linear_mcp", "Linear MCP")],
      mcpCatalog: [catalogEntry("linear-mcp", "Linear")],
    })

    const linear = vendors.find((vendor) => vendor.id === "linear")
    expect(linear?.oauthProviders).toEqual([])
    expect(linear && vendorAuthKinds(linear)).toEqual(["mcp"])
  })

  it("puts custom providers and non-catalog MCP servers under Custom", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      providers: [provider("custom_internal", "Internal SSO")],
      mcpCatalog: [catalogEntry("sentry-mcp", "Sentry", "connected", "mcp-1")],
      workspaceMcpServers: [workspaceServer("mcp-1"), workspaceServer("mcp-2")],
    })

    const custom = vendors.find((vendor) => vendor.id === CUSTOM_VENDOR_ID)
    expect(custom?.oauthProviders.map((item) => item.id)).toEqual([
      "custom_internal",
    ])
    // mcp-1 backs the Sentry catalog server, so it is not a custom server.
    expect(custom?.workspaceMcpServers.map((item) => item.id)).toEqual([
      "mcp-2",
    ])
    expect(findVendorByProviderId(vendors, "custom_internal")?.id).toBe(
      CUSTOM_VENDOR_ID
    )
  })

  it("always lists Custom, with OAuth and MCP, so there is a place to add", () => {
    const [custom] = buildIntegrationVendors(EMPTY)

    expect(custom.id).toBe(CUSTOM_VENDOR_ID)
    expect(vendorAuthKinds(custom)).toEqual(["oauth", "mcp"])
    expect(isVendorConnected(custom)).toBe(false)
  })

  it("names a credential that collides with an Object.prototype key", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      secretDefinitions: [definition("constructor")],
    })

    expect(vendors.find((vendor) => vendor.id === "constructor")?.name).toBe(
      "Constructor"
    )
  })

  it("keeps one Custom vendor when a credential is named custom", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      secretDefinitions: [definition("custom")],
      providers: [provider("custom_internal", "Internal")],
    })

    const custom = vendors.filter((vendor) => vendor.id === CUSTOM_VENDOR_ID)
    expect(custom).toHaveLength(1)
    expect(custom[0].name).toBe("Custom")
    expect(custom[0].credentials).toHaveLength(1)
    expect(custom[0].oauthProviders.map((item) => item.id)).toEqual([
      "custom_internal",
    ])
  })

  it("matches a search against the integrations inside a vendor", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      providers: [provider("google_gmail", "Gmail")],
    })
    const google = vendors.find((vendor) => vendor.id === "google")

    expect(google && vendorMatchesSearch(google, "gmail")).toBe(true)
    expect(google && vendorMatchesSearch(google, "slack")).toBe(false)
  })

  it("matches a search against MCP server URLs, slugs and descriptions", () => {
    const vendors = buildIntegrationVendors({
      ...EMPTY,
      workspaceMcpServers: [
        {
          ...workspaceServer("server-1"),
          description: "Ticket lookups",
          server_uri: "https://mcp.example.com/sse",
        },
      ],
    })
    const custom = vendors.find((vendor) => vendor.id === CUSTOM_VENDOR_ID)

    expect(custom && vendorMatchesSearch(custom, "mcp.example.com")).toBe(true)
    expect(custom && vendorMatchesSearch(custom, "internal-tools")).toBe(true)
    expect(custom && vendorMatchesSearch(custom, "ticket")).toBe(true)
    expect(custom && vendorMatchesSearch(custom, "slack")).toBe(false)
  })
})
