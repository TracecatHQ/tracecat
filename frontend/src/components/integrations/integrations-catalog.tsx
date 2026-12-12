"use client"

import { KeyRound, Link2, Lock, Sparkles, Unlink2 } from "lucide-react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback, useEffect, useMemo, useState } from "react"
import {
  mcpIntegrationsListMcpIntegrations,
  mcpIntegrationsListPlatformMcpCatalog,
} from "@/client"
import type {
  MCPIntegrationRead,
  PlatformMCPCatalogListResponse,
} from "@/client/types.gen"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CatalogHeader,
  type CatalogHeaderPillOption,
} from "@/components/catalog/catalog-header"
import {
  getMcpProviderIconId,
  ProviderIcon,
  SecretIcon,
} from "@/components/icons"
import {
  FULL_MCP_CATALOG_QUERY,
  McpServersCatalog,
} from "@/components/integrations/mcp-servers-catalog"
import { OAuthProvidersList } from "@/components/integrations/oauth-providers-list"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { isCodeEditorPanelEscape } from "@/components/ui/dialog"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { workspaceSecretTypeLabels } from "@/components/workspaces/credentials-utils"
import { WorkspaceCredentialsInventory } from "@/components/workspaces/workspace-credentials-inventory"
import type { TracecatApiError } from "@/lib/errors"
import {
  useIntegrations,
  useSecretDefinitions,
  useWorkspaceSecrets,
} from "@/lib/hooks"
import {
  buildIntegrationVendors,
  CUSTOM_VENDOR_ID,
  findVendorByProviderId,
  INTEGRATION_AUTH_KINDS,
  type IntegrationAuthKind,
  type IntegrationVendor,
  isVendorConnected,
  vendorAuthKinds,
  vendorConnections,
  vendorMatchesSearch,
  vendorSecretTypes,
} from "@/lib/integration-vendors"
import { useQuery } from "@/lib/query"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Query parameter naming the vendor whose drawer is open. */
export const INTEGRATION_VENDOR_PARAM = "vendor"
/** Query parameter naming the open drawer tab. */
export const INTEGRATION_TAB_PARAM = "tab"

const AUTH_KIND_LABELS: Record<IntegrationAuthKind, string> = {
  api: "API",
  oauth: "OAuth",
  mcp: "MCP",
}

const AUTH_KIND_FILTERS: Array<CatalogHeaderPillOption<IntegrationAuthKind>> = [
  { value: "api", label: "API", icon: KeyRound },
  { value: "oauth", label: "OAuth", icon: Lock },
  { value: "mcp", label: "MCP", icon: Sparkles },
]

type ConnectionFilter = "all" | "connected" | "not_connected"

function parseConnectionFilter(value: string): ConnectionFilter {
  if (value === "connected" || value === "not_connected") return value
  return "all"
}

function parseAuthKind(value: string | null | undefined) {
  return INTEGRATION_AUTH_KINDS.find((kind) => kind === value) ?? null
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`
}

/** What a vendor's API credentials are, e.g. "API key" or "SSH key". */
function apiAuthLabel(vendor: IntegrationVendor): string {
  const labels = vendorSecretTypes(vendor).map((type) => {
    if (type === "custom") return "API key"
    if (type === "github_app") return "GitHub app"
    return workspaceSecretTypeLabels[type]
  })
  return labels.join(", ")
}

/**
 * Integrations grouped by vendor: built-in credentials, OAuth providers and
 * MCP servers in one list, each vendor opening a drawer with a tab per auth
 * kind. The open vendor and tab live in the URL.
 */
export function IntegrationsCatalog() {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const canReadIntegrations = useScopeCheck("integration:read")
  const canReadSecrets = useScopeCheck("secret:read")

  const [searchQuery, setSearchQuery] = useState("")
  // `?tab=mcp` without a vendor (the old MCP servers page) filters the list.
  const [authFilters, setAuthFilters] = useState<IntegrationAuthKind[]>(() => {
    const kind = parseAuthKind(searchParams?.get(INTEGRATION_TAB_PARAM))
    const hasVendor = searchParams?.has(INTEGRATION_VENDOR_PARAM) === true
    return kind && !hasVendor ? [kind] : []
  })
  const [connectionFilter, setConnectionFilter] =
    useState<ConnectionFilter>("all")

  const { secretDefinitions, secretDefinitionsIsLoading } =
    useSecretDefinitions(workspaceId)
  const { secrets, secretsIsLoading } = useWorkspaceSecrets(workspaceId, {
    listEnabled: canReadSecrets === true,
  })
  const { providers, providersIsLoading, providersError } =
    useIntegrations(workspaceId)
  const integrationsEnabled = Boolean(
    workspaceId && canReadIntegrations === true
  )
  // Same keys as McpServersCatalog, so the drawer reuses these results.
  const { data: catalogData, isLoading: catalogIsLoading } = useQuery<
    PlatformMCPCatalogListResponse,
    TracecatApiError
  >({
    queryKey: [
      "mcp-catalog",
      workspaceId,
      FULL_MCP_CATALOG_QUERY.search,
      FULL_MCP_CATALOG_QUERY.category,
    ],
    queryFn: async () =>
      await mcpIntegrationsListPlatformMcpCatalog({ workspaceId, limit: 100 }),
    enabled: integrationsEnabled,
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
  })
  const { data: workspaceMcpServers, isLoading: workspaceMcpIsLoading } =
    useQuery<MCPIntegrationRead[], TracecatApiError>({
      queryKey: ["mcp-integrations", workspaceId, "workspace"],
      queryFn: async () =>
        await mcpIntegrationsListMcpIntegrations({
          workspaceId,
          source: "workspace",
        }),
      enabled: integrationsEnabled,
      staleTime: 5 * 60 * 1000,
      refetchOnWindowFocus: false,
    })

  const vendors = useMemo(
    () =>
      buildIntegrationVendors({
        secretDefinitions:
          canReadSecrets === true ? (secretDefinitions ?? []) : [],
        secrets: secrets ?? [],
        providers: canReadIntegrations === true ? (providers ?? []) : [],
        mcpCatalog: catalogData?.items ?? [],
        workspaceMcpServers: workspaceMcpServers ?? [],
      }),
    [
      canReadIntegrations,
      canReadSecrets,
      catalogData?.items,
      providers,
      secretDefinitions,
      secrets,
      workspaceMcpServers,
    ]
  )

  const filteredVendors = useMemo(() => {
    const query = searchQuery.trim().toLowerCase()
    return vendors
      .filter((vendor) => {
        if (query && !vendorMatchesSearch(vendor, query)) return false
        const kinds = visibleAuthKinds(vendor, canReadIntegrations === true)
        if (kinds.length === 0) return false
        if (
          authFilters.length > 0 &&
          !authFilters.some((kind) => kinds.includes(kind))
        ) {
          return false
        }
        if (connectionFilter === "all") return true
        return isVendorConnected(vendor) === (connectionFilter === "connected")
      })
      .sort(
        (a, b) => Number(isVendorConnected(b)) - Number(isVendorConnected(a))
      )
  }, [authFilters, canReadIntegrations, connectionFilter, searchQuery, vendors])

  const vendorParam = searchParams?.get(INTEGRATION_VENDOR_PARAM) ?? null
  const tabParam = parseAuthKind(searchParams?.get(INTEGRATION_TAB_PARAM))
  const connectParam = searchParams?.get("connect") ?? null
  const mcpDeepLink =
    searchParams?.has("createMcpServer") === true ||
    searchParams?.has("mcp_verify_error") === true

  // Deep links name a provider or an MCP action, not a vendor. The drawer
  // that handles one strips it from the URL, so remember which drawer it
  // opened or the drawer would close with the parameter.
  const [pinned, setPinned] = useState<{
    vendorId: string
    tab: IntegrationAuthKind
  } | null>(null)
  let deepLink = pinned
  if (connectParam) {
    const vendor = findVendorByProviderId(vendors, connectParam)
    deepLink = vendor ? { vendorId: vendor.id, tab: "oauth" } : pinned
  } else if (mcpDeepLink) {
    deepLink = { vendorId: CUSTOM_VENDOR_ID, tab: "mcp" }
  }
  const deepLinkVendorId = deepLink?.vendorId ?? null
  const deepLinkTab = deepLink?.tab ?? null
  useEffect(() => {
    if (vendorParam || !deepLinkVendorId || !deepLinkTab) return
    setPinned((previous) =>
      previous?.vendorId === deepLinkVendorId && previous.tab === deepLinkTab
        ? previous
        : { vendorId: deepLinkVendorId, tab: deepLinkTab }
    )
  }, [deepLinkTab, deepLinkVendorId, vendorParam])

  const openVendorId = vendorParam ?? deepLinkVendorId
  const openVendor = vendors.find(
    (vendor) =>
      vendor.id === openVendorId &&
      visibleAuthKinds(vendor, canReadIntegrations === true).length > 0
  )

  const setDrawer = useCallback(
    (vendorId: string | null, tab: IntegrationAuthKind | null) => {
      if (!pathname) return
      setPinned(null)
      const params = new URLSearchParams(searchParams?.toString() ?? "")
      if (vendorId) {
        params.set(INTEGRATION_VENDOR_PARAM, vendorId)
      } else {
        params.delete(INTEGRATION_VENDOR_PARAM)
      }
      if (vendorId && tab) {
        params.set(INTEGRATION_TAB_PARAM, tab)
      } else {
        params.delete(INTEGRATION_TAB_PARAM)
      }
      const query = params.toString()
      router.replace(query ? `${pathname}?${query}` : pathname, {
        scroll: false,
      })
    },
    [pathname, router, searchParams]
  )

  if (
    canReadIntegrations === undefined ||
    canReadSecrets === undefined ||
    (canReadIntegrations && providersIsLoading) ||
    (canReadSecrets && (secretDefinitionsIsLoading || secretsIsLoading)) ||
    (integrationsEnabled && (catalogIsLoading || workspaceMcpIsLoading))
  ) {
    return <CenteredSpinner />
  }
  // Built-in credentials are only listed here, so `secret:read` is enough.
  if (!canReadIntegrations && !canReadSecrets) {
    return null
  }
  if (canReadIntegrations && providersError) {
    return <AlertNotification level="error" message={providersError.message} />
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <CatalogHeader
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        searchPlaceholder="Search integrations..."
        pillFilters={AUTH_KIND_FILTERS}
        activePillFilters={authFilters}
        onPillFilterToggle={(kind) =>
          setAuthFilters((previous) =>
            previous.includes(kind)
              ? previous.filter((value) => value !== kind)
              : [...previous, kind]
          )
        }
        selectFilters={[
          {
            key: "connection",
            value: connectionFilter,
            onValueChange: (value) =>
              setConnectionFilter(parseConnectionFilter(value)),
            placeholder: "Connection",
            allValue: "all",
            options: [
              { value: "all", label: "All connections" },
              { value: "connected", label: "Connected", icon: Link2 },
              { value: "not_connected", label: "Not connected", icon: Unlink2 },
            ],
          },
        ]}
        displayCount={filteredVendors.length}
        countLabel="integrations"
      />
      <ScrollArea className="min-h-0 flex-1">
        <ul className="w-full pb-10" aria-label="Integrations">
          {filteredVendors.map((vendor) => (
            <li key={vendor.id} className="border-b border-border/50">
              <VendorRow
                vendor={vendor}
                selected={openVendor?.id === vendor.id}
                onOpen={() => setDrawer(vendor.id, null)}
              />
            </li>
          ))}
        </ul>
        {filteredVendors.length === 0 ? (
          <p className="py-12 text-center text-sm text-muted-foreground">
            No integrations match your filters.
          </p>
        ) : null}
      </ScrollArea>
      <VendorDrawer
        vendor={openVendor ?? null}
        tab={vendorParam ? tabParam : deepLinkTab}
        onTabChange={(tab) => {
          if (openVendor) setDrawer(openVendor.id, tab)
        }}
        onClose={() => setDrawer(null, null)}
      />
    </div>
  )
}

function VendorIcon({
  vendor,
  className,
}: {
  vendor: IntegrationVendor
  className?: string
}) {
  const [credential] = vendor.credentials
  const [provider] = vendor.oauthProviders
  const [server] = vendor.mcpServers
  if (vendor.id !== CUSTOM_VENDOR_ID && credential) {
    return (
      <SecretIcon
        secretName={credential.definition.name}
        actions={credential.definition.actions}
        className={className}
      />
    )
  }
  if (vendor.id !== CUSTOM_VENDOR_ID && provider) {
    return <ProviderIcon providerId={provider.id} className={className} />
  }
  return (
    <ProviderIcon
      providerId={
        server
          ? getMcpProviderIconId(server.provider_id ?? server.slug)
          : "custom"
      }
      className={className}
    />
  )
}

/** What is connected for a vendor, one phrase per connected auth kind. */
function connectionSummary(vendor: IntegrationVendor): string[] {
  const connections = vendorConnections(vendor)
  const parts: string[] = []
  if (connections.credentialEnvironments > 0) {
    parts.push(
      `API: ${plural(connections.credentialEnvironments, "environment")}`
    )
  }
  if (connections.oauthConnected > 0) {
    parts.push(`OAuth: ${connections.oauthConnected} connected`)
  }
  if (connections.mcpConnected > 0) {
    parts.push(`MCP: ${connections.mcpConnected} connected`)
  }
  return parts
}

/** Without `integration:read`, only a vendor's built-in credentials are shown. */
function visibleAuthKinds(
  vendor: IntegrationVendor,
  canReadIntegrations: boolean
): IntegrationAuthKind[] {
  const kinds = vendorAuthKinds(vendor)
  return canReadIntegrations ? kinds : kinds.filter((kind) => kind === "api")
}

function VendorRow({
  vendor,
  selected,
  onOpen,
}: {
  vendor: IntegrationVendor
  selected: boolean
  onOpen: () => void
}) {
  const canReadIntegrations = useScopeCheck("integration:read") === true
  const kinds = visibleAuthKinds(vendor, canReadIntegrations)
  const summary = connectionSummary(vendor)
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-label={`Open ${vendor.name}`}
      className={cn(
        "flex w-full items-center gap-3 px-3 py-2 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
        selected && "bg-muted/50"
      )}
    >
      <VendorIcon vendor={vendor} className="size-6 shrink-0 rounded" />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-xs font-medium">{vendor.name}</span>
        <span
          className={cn(
            "truncate text-[11px] text-muted-foreground",
            summary.length > 0 && "text-foreground"
          )}
        >
          {summary.length > 0 ? summary.join(" · ") : "Not connected"}
        </span>
      </span>
      <span className="flex shrink-0 items-center gap-1">
        {kinds.map((kind) => (
          <Badge
            key={kind}
            variant="outline"
            className="h-5 px-1.5 text-[10px] font-normal text-muted-foreground"
          >
            {kind === "api" ? apiAuthLabel(vendor) : AUTH_KIND_LABELS[kind]}
          </Badge>
        ))}
      </span>
    </button>
  )
}

function preventDismiss(event: Event) {
  event.preventDefault()
}

/** Keep the drawer open on an Escape that closes a code editor's panel. */
function keepOpenOnEditorEscape(event: KeyboardEvent) {
  if (isCodeEditorPanelEscape(event)) {
    event.preventDefault()
  }
}

function tabCount(vendor: IntegrationVendor, kind: IntegrationAuthKind) {
  const connections = vendorConnections(vendor)
  if (kind === "api") return connections.credentialEnvironments
  if (kind === "oauth") return connections.oauthConnected
  return connections.mcpConnected
}

/**
 * A vendor's connections in a non-modal sheet on the left edge, so the list
 * stays usable: picking another vendor swaps the drawer's content.
 */
function VendorDrawer({
  vendor,
  tab,
  onTabChange,
  onClose,
}: {
  vendor: IntegrationVendor | null
  tab: IntegrationAuthKind | null
  onTabChange: (tab: IntegrationAuthKind) => void
  onClose: () => void
}) {
  // Keep the last vendor rendered while the sheet animates out.
  const [lastVendor, setLastVendor] = useState(vendor)
  useEffect(() => {
    if (vendor) setLastVendor(vendor)
  }, [vendor])
  const shown = vendor ?? lastVendor

  const canReadIntegrations = useScopeCheck("integration:read") === true
  const kinds = shown ? visibleAuthKinds(shown, canReadIntegrations) : []
  const activeTab = tab && kinds.includes(tab) ? tab : kinds[0]
  const credentialNames = useMemo(
    () => new Set(shown?.credentials.map((item) => item.definition.name) ?? []),
    [shown]
  )
  const providerIds = useMemo(
    () => new Set(shown?.oauthProviders.map((provider) => provider.id) ?? []),
    [shown]
  )
  const mcpSlugs = useMemo(
    () => new Set(shown?.mcpServers.map((entry) => entry.slug) ?? []),
    [shown]
  )
  const isCustom = shown?.id === CUSTOM_VENDOR_ID

  return (
    <Sheet
      modal={false}
      open={vendor !== null}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) onClose()
      }}
    >
      <SheetContent
        side="left"
        className="flex w-[min(36rem,100vw)] max-w-none flex-col gap-0 p-0 shadow-none sm:max-w-none"
        onPointerDownOutside={preventDismiss}
        onInteractOutside={preventDismiss}
        onFocusOutside={preventDismiss}
        onEscapeKeyDown={keepOpenOnEditorEscape}
      >
        {shown ? (
          <>
            <SheetHeader className="shrink-0 flex-row items-center gap-3 space-y-0 border-b px-4 py-3 pr-12 text-left">
              <VendorIcon vendor={shown} className="size-8 shrink-0 rounded" />
              <div className="flex min-w-0 flex-col">
                <SheetTitle className="truncate text-sm font-medium">
                  {shown.name}
                </SheetTitle>
                <SheetDescription className="truncate text-xs">
                  {isCustom && canReadIntegrations
                    ? "Your own OAuth providers and MCP servers"
                    : `Supports ${kinds
                        .map((kind) =>
                          kind === "api"
                            ? apiAuthLabel(shown)
                            : AUTH_KIND_LABELS[kind]
                        )
                        .join(", ")}`}
                </SheetDescription>
              </div>
            </SheetHeader>
            {activeTab ? (
              <Tabs
                value={activeTab}
                onValueChange={(value) => {
                  const next = parseAuthKind(value)
                  if (next) onTabChange(next)
                }}
                className="flex min-h-0 flex-1 flex-col"
              >
                <TabsList className="h-9 w-full shrink-0 justify-start gap-4 rounded-none border-b bg-transparent px-4 py-0">
                  {kinds.map((kind) => {
                    const count = tabCount(shown, kind)
                    return (
                      <TabsTrigger
                        key={kind}
                        value={kind}
                        className="h-9 gap-1.5 rounded-none border-b-2 border-transparent px-0 text-xs shadow-none data-[state=active]:border-foreground data-[state=active]:bg-transparent data-[state=active]:shadow-none"
                      >
                        {AUTH_KIND_LABELS[kind]}
                        {count > 0 ? (
                          <span className="text-muted-foreground">{count}</span>
                        ) : null}
                      </TabsTrigger>
                    )
                  })}
                </TabsList>
                {kinds.includes("api") ? (
                  <TabsContent value="api" className="mt-0 min-h-0 flex-1">
                    <WorkspaceCredentialsInventory
                      names={credentialNames}
                      embedded
                    />
                  </TabsContent>
                ) : null}
                {kinds.includes("oauth") ? (
                  <TabsContent value="oauth" className="mt-0 min-h-0 flex-1">
                    <OAuthProvidersList providerIds={providerIds} />
                  </TabsContent>
                ) : null}
                {kinds.includes("mcp") ? (
                  <TabsContent value="mcp" className="mt-0 min-h-0 flex-1">
                    <McpServersCatalog
                      slugs={mcpSlugs}
                      showWorkspaceServers={isCustom}
                    />
                  </TabsContent>
                ) : null}
              </Tabs>
            ) : null}
          </>
        ) : null}
      </SheetContent>
    </Sheet>
  )
}
