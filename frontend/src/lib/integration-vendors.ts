import type {
  MCPIntegrationRead,
  PlatformMCPCatalogRead,
  ProviderReadMinimal,
  SecretDefinition,
  SecretType,
} from "@/client"
import { isCustomOAuthProvider, isMcpProvider } from "@/lib/integrations"

/** Prefix for vendor IDs representing workspace-defined custom OAuth providers. */
export const CUSTOM_OAUTH_VENDOR_PREFIX = "custom-oauth:"

/** Prefix for vendor IDs representing workspace-defined custom MCP servers. */
export const CUSTOM_MCP_VENDOR_PREFIX = "custom-mcp:"

/** A way to authenticate to a vendor. */
export type IntegrationAuthKind = "api" | "oauth" | "mcp"

/** Order the auth kinds appear in, as tabs and as badges. */
export const INTEGRATION_AUTH_KINDS: readonly IntegrationAuthKind[] = [
  "api",
  "oauth",
  "mcp",
]

/** A built-in credential of a vendor and the environments it is stored for. */
export interface VendorCredential {
  definition: SecretDefinition
  environments: string[]
}

/** Everything Tracecat can connect to for one vendor or custom integration. */
export interface IntegrationVendor {
  id: string
  name: string
  /** True for workspace-defined custom OAuth providers and custom MCP servers. */
  isCustom: boolean
  credentials: VendorCredential[]
  oauthProviders: ProviderReadMinimal[]
  mcpServers: PlatformMCPCatalogRead[]
  /** Workspace MCP servers that are not in the catalog. */
  workspaceMcpServers: MCPIntegrationRead[]
}

/** How much of a vendor is connected, per auth kind. */
export interface VendorConnections {
  /** Credential environments stored across the vendor's credentials. */
  credentialEnvironments: number
  oauthConnected: number
  mcpConnected: number
}

/**
 * Vendors that ship several products under different names. An item belongs
 * to the vendor when its key is the prefix or starts with the prefix and `_`.
 */
const VENDOR_PREFIXES: ReadonlyArray<{
  prefixes: readonly string[]
  id: string
  name: string
}> = [
  { prefixes: ["google", "gmail"], id: "google", name: "Google" },
  { prefixes: ["microsoft", "azure"], id: "microsoft", name: "Microsoft" },
  { prefixes: ["github"], id: "github", name: "GitHub" },
  {
    prefixes: ["atlassian", "jira", "confluence"],
    id: "atlassian",
    name: "Atlassian",
  },
  { prefixes: ["aws", "amazon"], id: "aws", name: "AWS" },
  { prefixes: ["pan"], id: "palo_alto_networks", name: "Palo Alto Networks" },
  { prefixes: ["proofpoint"], id: "proofpoint", name: "Proofpoint" },
  { prefixes: ["elastic", "elasticsearch"], id: "elastic", name: "Elastic" },
  {
    prefixes: ["sentinel_one", "sentinelone"],
    id: "sentinel_one",
    name: "SentinelOne",
  },
  {
    prefixes: ["secure_annex", "secureannex"],
    id: "secure_annex",
    name: "Secure Annex",
  },
  { prefixes: ["onepassword"], id: "onepassword", name: "1Password" },
  { prefixes: ["wazuh"], id: "wazuh", name: "Wazuh" },
  { prefixes: ["tenable"], id: "tenable", name: "Tenable" },
  { prefixes: ["crowdsec"], id: "crowdsec", name: "CrowdSec" },
  { prefixes: ["grpc"], id: "grpc", name: "gRPC" },
]

/** Display names for keys whose title-cased form reads wrong. */
const VENDOR_NAMES = new Map<string, string>(
  Object.entries({
    abusech: "abuse.ch",
    abuseipdb: "AbuseIPDB",
    anyrun: "ANY.RUN",
    ca_cert: "CA certificate",
    hibp: "Have I Been Pwned",
    incident_io: "incident.io",
    ldap: "LDAP",
    misp: "MISP",
    mtls: "mTLS",
    opencti: "OpenCTI",
    smtp: "SMTP",
    sql: "SQL",
    ssh: "SSH",
    x: "X",
  })
)

function hasPrefix(key: string, prefix: string): boolean {
  return key === prefix || key.startsWith(`${prefix}_`)
}

/**
 * Normalize a credential name, provider ID or MCP catalog slug into the key
 * vendors are matched on: lowercase, underscores, no `mcp` suffix.
 */
export function normalizeVendorKey(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/_mcp$/, "")
    .replace(/^_+|_+$/g, "")
}

function titleCase(key: string): string {
  return key
    .split("_")
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ")
}

/** Strip the auth qualifier a provider name carries, e.g. "(Delegated)". */
function providerDisplayName(name: string): string {
  return name
    .replace(/\s*\([^)]*\)\s*$/, "")
    .replace(/\s+(MCP|OAuth)$/i, "")
    .trim()
}

interface VendorMember {
  key: string
  /** Name to give the vendor when this member's key names the vendor. */
  displayName: string | null
  add: (vendor: IntegrationVendor) => void
}

/** Sources {@link buildIntegrationVendors} groups by vendor. */
export interface IntegrationVendorSources {
  secretDefinitions: readonly SecretDefinition[]
  /** Stored workspace credentials, by name and environment. */
  secrets: ReadonlyArray<{ name: string; environment: string }>
  providers: readonly ProviderReadMinimal[]
  mcpCatalog: readonly PlatformMCPCatalogRead[]
  workspaceMcpServers: readonly MCPIntegrationRead[]
}

/**
 * Group built-in credentials, OAuth providers and MCP servers by vendor.
 *
 * The API has no vendor field, so the vendor is derived from each item's
 * name: known multi-product vendors by prefix, and otherwise an item joins
 * the vendor whose key is a prefix of its own (`splunk_hec` joins `splunk`).
 * Each custom OAuth provider and each custom workspace MCP server gets its own
 * vendor entry with `isCustom: true` so multiple custom integrations are
 * individually visible and manageable.
 */
export function buildIntegrationVendors({
  secretDefinitions,
  secrets,
  providers,
  mcpCatalog,
  workspaceMcpServers,
}: IntegrationVendorSources): IntegrationVendor[] {
  const environmentsByName = new Map<string, string[]>()
  for (const secret of secrets) {
    const environments = environmentsByName.get(secret.name) ?? []
    environments.push(secret.environment.trim() || "default")
    environmentsByName.set(secret.name, environments)
  }

  const members: VendorMember[] = []
  const customOAuthVendors = new Map<string, IntegrationVendor>()

  for (const definition of secretDefinitions) {
    members.push({
      key: normalizeVendorKey(definition.name),
      displayName: null,
      add: (vendor) =>
        vendor.credentials.push({
          definition,
          environments: [
            ...(environmentsByName.get(definition.name) ?? []),
          ].sort((a, b) => a.localeCompare(b)),
        }),
    })
  }
  for (const provider of providers) {
    // An MCP provider only backs its catalog server's OAuth flow.
    if (isMcpProvider(provider.id)) continue
    if (isCustomOAuthProvider(provider.id)) {
      const id = `${CUSTOM_OAUTH_VENDOR_PREFIX}${provider.id}`
      const existing =
        customOAuthVendors.get(id) ?? emptyVendor(id, provider.name, true)
      existing.oauthProviders.push(provider)
      customOAuthVendors.set(id, existing)
      continue
    }
    members.push({
      key: normalizeVendorKey(provider.id),
      displayName: providerDisplayName(provider.name),
      add: (vendor) => vendor.oauthProviders.push(provider),
    })
  }
  const catalogIntegrationIds = new Set<string>()
  for (const entry of mcpCatalog) {
    if (entry.mcp_integration_id) {
      catalogIntegrationIds.add(entry.mcp_integration_id)
    }
    members.push({
      key: normalizeVendorKey(entry.slug),
      displayName: providerDisplayName(entry.name),
      add: (vendor) => vendor.mcpServers.push(entry),
    })
  }

  // Shortest keys first, so a vendor exists before its longer-named products.
  const sortedMembers = [...members].sort(
    (a, b) => a.key.length - b.key.length || a.key.localeCompare(b.key)
  )
  const vendors = new Map<string, IntegrationVendor>()
  for (const member of sortedMembers) {
    const known = VENDOR_PREFIXES.find((vendor) =>
      vendor.prefixes.some((prefix) => hasPrefix(member.key, prefix))
    )
    let vendor: IntegrationVendor | undefined
    if (known) {
      vendor = vendors.get(known.id) ?? emptyVendor(known.id, known.name, false)
    } else {
      const parentId = [...vendors.keys()].find(
        (id) => id !== member.key && hasPrefix(member.key, id)
      )
      vendor =
        vendors.get(parentId ?? member.key) ??
        emptyVendor(
          member.key,
          VENDOR_NAMES.get(member.key) ??
            member.displayName ??
            titleCase(member.key),
          false
        )
      // A credential names the vendor in snake case; prefer a real name.
      if (
        vendor.id === member.key &&
        member.displayName &&
        !VENDOR_NAMES.get(member.key)
      ) {
        vendor.name = member.displayName
      }
    }
    vendors.set(vendor.id, vendor)
    member.add(vendor)
  }

  for (const customVendor of customOAuthVendors.values()) {
    vendors.set(customVendor.id, customVendor)
  }

  for (const server of workspaceMcpServers) {
    if (catalogIntegrationIds.has(server.id)) continue
    const id = `${CUSTOM_MCP_VENDOR_PREFIX}${server.id}`
    const customVendor = emptyVendor(id, server.name, true)
    customVendor.workspaceMcpServers.push(server)
    vendors.set(id, customVendor)
  }

  const result = [...vendors.values()]
  return result.sort((a, b) =>
    a.name.localeCompare(b.name, undefined, { sensitivity: "base" })
  )
}

function emptyVendor(
  id: string,
  name: string,
  isCustom: boolean
): IntegrationVendor {
  return {
    id,
    name,
    isCustom,
    credentials: [],
    oauthProviders: [],
    mcpServers: [],
    workspaceMcpServers: [],
  }
}

/** Auth kinds a vendor supports, in display order. */
export function vendorAuthKinds(
  vendor: IntegrationVendor
): IntegrationAuthKind[] {
  const supported: Record<IntegrationAuthKind, boolean> = {
    api: vendor.credentials.length > 0,
    oauth: vendor.oauthProviders.length > 0,
    mcp: vendor.mcpServers.length > 0 || vendor.workspaceMcpServers.length > 0,
  }
  return INTEGRATION_AUTH_KINDS.filter((kind) => supported[kind])
}

/** Best single-line description available for a vendor tile. */
export function vendorDescription(vendor: IntegrationVendor): string | null {
  for (const server of vendor.mcpServers) {
    const trimmed = server.description?.trim()
    if (trimmed) return trimmed
  }
  for (const provider of vendor.oauthProviders) {
    const trimmed = provider.description?.trim()
    if (trimmed) return trimmed
  }
  for (const server of vendor.workspaceMcpServers) {
    const trimmed = server.description?.trim()
    if (trimmed) return trimmed
    if (server.server_type === "stdio") {
      return server.stdio_command
        ? `Stdio command: ${server.stdio_command}`
        : "Custom stdio MCP server"
    }
    const uri = server.server_uri?.trim()
    if (uri) return uri
    return "Custom MCP server"
  }
  return null
}

/** Count what is connected for a vendor, per auth kind. */
export function vendorConnections(
  vendor: IntegrationVendor
): VendorConnections {
  return {
    credentialEnvironments: vendor.credentials.reduce(
      (total, credential) => total + credential.environments.length,
      0
    ),
    oauthConnected: vendor.oauthProviders.filter(
      (provider) => provider.integration_status === "connected"
    ).length,
    mcpConnected:
      vendor.mcpServers.filter((entry) => entry.state === "connected").length +
      vendor.workspaceMcpServers.filter(
        (server) => server.state === "connected"
      ).length,
  }
}

/** Whether anything is connected for the vendor. */
export function isVendorConnected(vendor: IntegrationVendor): boolean {
  const connections = vendorConnections(vendor)
  return (
    connections.credentialEnvironments > 0 ||
    connections.oauthConnected > 0 ||
    connections.mcpConnected > 0
  )
}

/** Secret types of a vendor's built-in credentials. */
export function vendorSecretTypes(vendor: IntegrationVendor): SecretType[] {
  return Array.from(
    new Set(
      vendor.credentials.map(
        (credential) => credential.definition.secret_type ?? "custom"
      )
    )
  )
}

/** Find the vendor that owns an OAuth provider. */
export function findVendorByProviderId(
  vendors: readonly IntegrationVendor[],
  providerId: string
): IntegrationVendor | undefined {
  return vendors.find((vendor) =>
    vendor.oauthProviders.some((provider) => provider.id === providerId)
  )
}

/** Whether a lowercase search query matches the vendor or anything grouped in it. */
export function vendorMatchesSearch(
  vendor: IntegrationVendor,
  query: string
): boolean {
  const names = [
    vendor.name,
    ...vendor.credentials.map((credential) => credential.definition.name),
    ...vendor.oauthProviders.flatMap((provider) => [
      provider.name,
      provider.description,
    ]),
    ...vendor.mcpServers.flatMap((server) => [
      server.name,
      server.slug,
      server.description,
    ]),
    ...vendor.workspaceMcpServers.flatMap((server) => [
      server.name,
      server.slug,
      server.description,
      server.server_uri,
      server.stdio_command,
    ]),
  ]
  return names.some((name) => name?.toLowerCase().includes(query) === true)
}
