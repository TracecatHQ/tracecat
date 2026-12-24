"use client"

import { BlocksIcon, Check, KeyRound, Layers2, Plus } from "lucide-react"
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
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import {
  getMcpProviderIconId,
  ProviderIcon,
  SecretIcon,
} from "@/components/icons"
import { MCPIntegrationDialog } from "@/components/integrations/mcp-integration-dialog"
import {
  CREATE_MCP_SERVER_PARAM,
  FULL_MCP_CATALOG_QUERY,
  McpServersCatalog,
} from "@/components/integrations/mcp-servers-catalog"
import { OAuthProvidersList } from "@/components/integrations/oauth-providers-list"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { Badge } from "@/components/ui/badge"
import { isCodeEditorPanelEscape } from "@/components/ui/dialog"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { workspaceSecretTypeLabels } from "@/components/workspaces/credentials-utils"
import { WorkspaceCredentialsInventory } from "@/components/workspaces/workspace-credentials-inventory"
import { useSlackUdfChannelBotAuth } from "@/hooks/use-agent-channel-bots"
import type { TracecatApiError } from "@/lib/errors"
import {
  useIntegrations,
  useSecretDefinitions,
  useWorkspaceSecrets,
} from "@/lib/hooks"
import {
  buildIntegrationVendors,
  findVendorByProviderId,
  INTEGRATION_AUTH_KINDS,
  type IntegrationAuthKind,
  type IntegrationVendor,
  isVendorConnected,
  vendorAuthKinds,
  vendorConnections,
  vendorDescription,
  vendorMatchesSearch,
  vendorSecretTypes,
} from "@/lib/integration-vendors"
import { useQuery, useQueryClient } from "@/lib/query"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Query parameter naming the vendor whose drawer is open. */
export const INTEGRATION_VENDOR_PARAM = "vendor"
/** Query parameter naming the open drawer tab. */
export const INTEGRATION_TAB_PARAM = "tab"
const MCP_VERIFY_ERROR_PARAM = "mcp_verify_error"

const AUTH_KIND_LABELS: Record<IntegrationAuthKind, string> = {
  api: "API",
  oauth: "OAuth",
  mcp: "MCP",
}

const AUTH_FILTER_OPTIONS: Array<{
  value: IntegrationAuthKind
  label: string
}> = INTEGRATION_AUTH_KINDS.map((kind) => ({
  value: kind,
  label: AUTH_KIND_LABELS[kind],
}))

type SourceValue = "prebuilt" | "custom"

const SOURCE_FILTER_OPTIONS: Array<{ value: SourceValue; label: string }> = [
  { value: "prebuilt", label: "Pre-built" },
  { value: "custom", label: "Custom" },
]

function isSourceValue(value: string): value is SourceValue {
  return value === "prebuilt" || value === "custom"
}

function isAuthKind(value: string): value is IntegrationAuthKind {
  return INTEGRATION_AUTH_KINDS.some((kind) => kind === value)
}

type ConnectionFilter = "all" | "connected" | "not_connected"

const CONNECTION_FILTER_OPTIONS: Array<{
  value: ConnectionFilter
  label: string
}> = [
  { value: "all", label: "All" },
  { value: "connected", label: "Connected" },
  { value: "not_connected", label: "Not connected" },
]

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

/** One-line description shown below the vendor name in a grid tile. */
function tileDescription(vendor: IntegrationVendor): string {
  const description = vendorDescription(vendor)
  if (description) return description
  if (vendor.credentials.length > 0) {
    const actionCount = vendor.credentials.reduce(
      (sum, item) => sum + item.definition.action_count,
      0
    )
    const authLabel = apiAuthLabel(vendor)
    return actionCount > 0
      ? `${authLabel} · ${plural(actionCount, "action")}`
      : authLabel
  }
  if (vendor.isCustom && vendor.oauthProviders.length > 0) {
    return "Custom OAuth provider"
  }
  if (vendor.isCustom && vendor.workspaceMcpServers.length > 0) {
    return "Custom MCP server"
  }
  return "Configure integration"
}

/**
 * Integrations grouped by vendor: built-in credentials, OAuth providers and
 * MCP servers in a responsive 3-column grid, each tile opening a drawer with a
 * tab per auth kind. Custom OAuth providers and custom MCP servers each render
 * as their own tile. The open vendor and tab live in the URL. A custom MCP
 * server is created in a dialog (`?createMcpServer`), not in the drawer.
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
  const [authFilter, setAuthFilter] = useState<
    MultiFilterState<IntegrationAuthKind>
  >(() => {
    const kind = parseAuthKind(searchParams?.get(INTEGRATION_TAB_PARAM))
    const hasVendor = searchParams?.has(INTEGRATION_VENDOR_PARAM) === true
    return kind && !hasVendor
      ? { values: [kind], mode: "include" }
      : createEmptyMultiFilter()
  })
  const [connectionFilter, setConnectionFilter] =
    useState<ConnectionFilter>("all")
  const [sourceFilter, setSourceFilter] = useState<
    MultiFilterState<SourceValue>
  >(createEmptyMultiFilter)

  const { secretDefinitions, secretDefinitionsIsLoading } =
    useSecretDefinitions(workspaceId)
  const { secrets, secretsIsLoading } = useWorkspaceSecrets(workspaceId, {
    listEnabled: canReadSecrets === true,
  })
  const { slackUdfAuth } = useSlackUdfChannelBotAuth(workspaceId, {
    enabled: canReadSecrets === true,
    source: "secrets",
  })
  const slackChannelBotActive = slackUdfAuth?.is_active === true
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

  const vendors = useMemo(() => {
    const built = buildIntegrationVendors({
      secretDefinitions:
        canReadSecrets === true ? (secretDefinitions ?? []) : [],
      secrets: secrets ?? [],
      providers: canReadIntegrations === true ? (providers ?? []) : [],
      mcpCatalog: catalogData?.items ?? [],
      workspaceMcpServers: workspaceMcpServers ?? [],
    })
    if (!slackChannelBotActive) {
      return built
    }
    return built.map((vendor) => {
      if (vendor.id !== "slack") {
        return vendor
      }
      return {
        ...vendor,
        credentials: vendor.credentials.map((credential) => {
          if (credential.definition.name !== "slack") {
            return credential
          }
          if (credential.environments.includes("default")) {
            return credential
          }
          return {
            ...credential,
            environments: ["default", ...credential.environments],
          }
        }),
      }
    })
  }, [
    canReadIntegrations,
    canReadSecrets,
    catalogData?.items,
    providers,
    secretDefinitions,
    secrets,
    slackChannelBotActive,
    workspaceMcpServers,
  ])

  const visibleVendors = useMemo(
    () =>
      vendors.filter(
        (vendor) =>
          visibleAuthKinds(vendor, canReadIntegrations === true).length > 0
      ),
    [canReadIntegrations, vendors]
  )

  const connectedVendorCount = useMemo(
    () => visibleVendors.filter((vendor) => isVendorConnected(vendor)).length,
    [visibleVendors]
  )

  const filteredVendors = useMemo(() => {
    const query = searchQuery.trim().toLowerCase()
    return visibleVendors
      .filter((vendor) => {
        if (query && !vendorMatchesSearch(vendor, query)) return false
        const kinds = visibleAuthKinds(vendor, canReadIntegrations === true)
        if (!matchesMultiFilter(kinds, authFilter)) return false
        const sourceValue: SourceValue = vendor.isCustom ? "custom" : "prebuilt"
        if (!matchesMultiFilter(sourceValue, sourceFilter)) return false
        if (connectionFilter === "all") return true
        return isVendorConnected(vendor) === (connectionFilter === "connected")
      })
      .sort(
        (a, b) => Number(isVendorConnected(b)) - Number(isVendorConnected(a))
      )
  }, [
    authFilter,
    canReadIntegrations,
    connectionFilter,
    searchQuery,
    sourceFilter,
    visibleVendors,
  ])

  const vendorParam = searchParams?.get(INTEGRATION_VENDOR_PARAM) ?? null
  const tabParam = parseAuthKind(searchParams?.get(INTEGRATION_TAB_PARAM))
  const connectParam = searchParams?.get("connect") ?? null
  const verifyErrorSignal = searchParams?.get(MCP_VERIFY_ERROR_PARAM) ?? null

  // Surface a connection verification failure carried back from an MCP OAuth
  // callback redirect even when no vendor drawer is open, then strip it.
  useEffect(() => {
    if (!verifyErrorSignal || !pathname) return
    toast({
      title: "Connection failed",
      description: verifyErrorSignal,
    })
    const params = new URLSearchParams(searchParams?.toString() ?? "")
    params.delete(MCP_VERIFY_ERROR_PARAM)
    const next = params.toString()
    router.replace(next ? `${pathname}?${next}` : pathname, { scroll: false })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [verifyErrorSignal, pathname, router])

  // `?createMcpServer` opens the custom MCP server dialog over the grid, with
  // no drawer behind it, then leaves the URL.
  const canCreateIntegrations = useScopeCheck("integration:create")
  const queryClient = useQueryClient()
  const createMcpSignal = searchParams?.get(CREATE_MCP_SERVER_PARAM) ?? null
  const [createMcpOpen, setCreateMcpOpen] = useState(false)
  useEffect(() => {
    if (!createMcpSignal || !pathname) return
    if (canCreateIntegrations === undefined) return
    if (canCreateIntegrations) setCreateMcpOpen(true)
    const params = new URLSearchParams(searchParams?.toString() ?? "")
    params.delete(CREATE_MCP_SERVER_PARAM)
    if (params.get(INTEGRATION_VENDOR_PARAM) === "custom") {
      params.delete(INTEGRATION_VENDOR_PARAM)
      params.delete(INTEGRATION_TAB_PARAM)
    }
    const next = params.toString()
    router.replace(next ? `${pathname}?${next}` : pathname, { scroll: false })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canCreateIntegrations, createMcpSignal, pathname, router])

  // Deep links name a provider, not a vendor. The drawer that handles one
  // strips it from the URL, so remember which drawer it opened or the drawer
  // would close with the parameter.
  const [pinned, setPinned] = useState<{
    vendorId: string
    tab: IntegrationAuthKind
  } | null>(null)
  let deepLink = pinned
  if (connectParam) {
    const vendor = findVendorByProviderId(vendors, connectParam)
    deepLink = vendor ? { vendorId: vendor.id, tab: "oauth" } : pinned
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
  const openVendor = visibleVendors.find((vendor) => vendor.id === openVendorId)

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

  const hasFilterChips =
    isMultiFilterActive(authFilter) || isMultiFilterActive(sourceFilter)
  const hasActiveFilters =
    searchQuery.trim().length > 0 ||
    connectionFilter !== "all" ||
    hasFilterChips

  const integrationFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "type",
      label: "Type",
      icon: <KeyRound className="size-3.5 text-muted-foreground" />,
      options: AUTH_FILTER_OPTIONS,
      value: authFilter.values,
      onChange: (values) =>
        setAuthFilter((prev) => ({
          ...prev,
          values: values.filter(isAuthKind),
        })),
    },
    {
      kind: "multi",
      key: "source",
      label: "Source",
      icon: <Layers2 className="size-3.5 text-muted-foreground" />,
      options: SOURCE_FILTER_OPTIONS,
      value: sourceFilter.values,
      onChange: (values) =>
        setSourceFilter((prev) => ({
          ...prev,
          values: values.filter(isSourceValue),
        })),
    },
  ]

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageToolbar
        actions={
          <span className="whitespace-nowrap text-xs text-muted-foreground">
            {plural(filteredVendors.length, "integration")}
          </span>
        }
      >
        <ListHeaderSearch
          placeholder="Search integrations..."
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          hasActiveFilters ? (
            <FilterResetButton
              onReset={() => {
                setSearchQuery("")
                setAuthFilter(createEmptyMultiFilter())
                setConnectionFilter("all")
                setSourceFilter(createEmptyMultiFilter())
              }}
            />
          ) : undefined
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Integration filters</legend>
          <div
            role="group"
            aria-label="Connection status"
            className="inline-flex h-6 items-center rounded-md border bg-muted/40 p-0.5 text-xs"
          >
            {CONNECTION_FILTER_OPTIONS.map((option) => {
              const active = connectionFilter === option.value
              return (
                <button
                  key={option.value}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setConnectionFilter(option.value)}
                  className={cn(
                    "inline-flex h-5 items-center gap-1 rounded-[4px] px-2 text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                    active
                      ? "bg-background font-medium text-foreground"
                      : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  <span>{option.label}</span>
                  {option.value === "connected" && connectedVendorCount > 0 ? (
                    <span className="text-[11px] text-muted-foreground">
                      {connectedVendorCount}
                    </span>
                  ) : null}
                </button>
              )
            })}
          </div>
          {/* Without `integration:read` every vendor is pre-built API-only. */}
          {canReadIntegrations ? (
            <>
              {isMultiFilterActive(authFilter) ? (
                <CaseMultiFilterChip
                  label="Type"
                  noun="type"
                  icon={<KeyRound className="size-3.5 text-muted-foreground" />}
                  options={AUTH_FILTER_OPTIONS}
                  value={authFilter.values}
                  onChange={(values) =>
                    setAuthFilter((prev) => ({
                      ...prev,
                      values: values.filter(isAuthKind),
                    }))
                  }
                  mode={authFilter.mode}
                  onModeChange={(mode) =>
                    setAuthFilter((prev) => ({ ...prev, mode }))
                  }
                />
              ) : null}
              {isMultiFilterActive(sourceFilter) ? (
                <CaseMultiFilterChip
                  label="Source"
                  noun="source"
                  icon={<Layers2 className="size-3.5 text-muted-foreground" />}
                  options={SOURCE_FILTER_OPTIONS}
                  value={sourceFilter.values}
                  onChange={(values) =>
                    setSourceFilter((prev) => ({
                      ...prev,
                      values: values.filter(isSourceValue),
                    }))
                  }
                  mode={sourceFilter.mode}
                  onModeChange={(mode) =>
                    setSourceFilter((prev) => ({ ...prev, mode }))
                  }
                />
              ) : null}
              <CaseAddFilterMenu
                properties={integrationFilterProperties}
                showLabel={!hasFilterChips}
              />
            </>
          ) : null}
        </fieldset>
      </PageFilterBar>
      <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
        {filteredVendors.length > 0 ? (
          <TooltipProvider delayDuration={250}>
            <ul
              className="grid grid-cols-1 gap-x-10 gap-y-3 py-4 pb-10 pl-3 pr-4 lg:grid-cols-2"
              aria-label="Integrations"
            >
              {filteredVendors.map((vendor) => (
                <li key={vendor.id} className="min-w-0">
                  <VendorTile
                    vendor={vendor}
                    selected={openVendor?.id === vendor.id}
                    onOpen={() => setDrawer(vendor.id, null)}
                  />
                </li>
              ))}
            </ul>
          </TooltipProvider>
        ) : (
          <ListEmptyState
            icon={BlocksIcon}
            title="No integrations found"
            description="No integrations found matching your criteria."
          />
        )}
      </div>
      <VendorDrawer
        vendor={openVendor ?? null}
        tab={vendorParam ? tabParam : deepLinkTab}
        onTabChange={(tab) => {
          if (openVendor) setDrawer(openVendor.id, tab)
        }}
        onClose={() => setDrawer(null, null)}
      />
      {createMcpOpen ? (
        <MCPIntegrationDialog
          open
          onOpenChange={(next) => {
            setCreateMcpOpen(next)
            if (!next) {
              queryClient.invalidateQueries({
                queryKey: ["mcp-catalog", workspaceId],
              })
              queryClient.invalidateQueries({
                queryKey: ["mcp-integrations", workspaceId],
              })
            }
          }}
          hideTrigger
        />
      ) : null}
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
  if (!vendor.isCustom && credential) {
    return (
      <SecretIcon
        secretName={credential.definition.name}
        actions={credential.definition.actions}
        className={className}
      />
    )
  }
  if (provider) {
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

/** Whether a specific auth kind has at least one active connection. */
function isKindConnected(
  vendor: IntegrationVendor,
  kind: IntegrationAuthKind
): boolean {
  const connections = vendorConnections(vendor)
  if (kind === "api") return connections.credentialEnvironments > 0
  if (kind === "oauth") return connections.oauthConnected > 0
  return connections.mcpConnected > 0
}

/** Without `integration:read`, only a vendor's built-in credentials are shown. */
function visibleAuthKinds(
  vendor: IntegrationVendor,
  canReadIntegrations: boolean
): IntegrationAuthKind[] {
  const kinds = vendorAuthKinds(vendor)
  return canReadIntegrations ? kinds : kinds.filter((kind) => kind === "api")
}

function VendorTile({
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
  const connected = summary.length > 0
  const subtitle = tileDescription(vendor)

  return (
    <RowMenuTarget>
      <div className="group/item flex items-center">
        <button
          type="button"
          onClick={onOpen}
          aria-label={`Open ${vendor.name}`}
          className={cn(
            "group flex w-full items-center gap-3.5 rounded-lg px-3 py-2.5 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
            selected && "bg-muted/60 ring-1 ring-inset ring-border"
          )}
        >
          <span className="flex size-11 shrink-0 items-center justify-center rounded-md border border-border/60 bg-background">
            <VendorIcon vendor={vendor} className="size-6 rounded-sm" />
          </span>
          <span className="flex min-w-0 flex-1 flex-col">
            <span className="flex min-w-0 items-center gap-1.5">
              <span className="truncate text-sm font-medium text-foreground">
                {vendor.name}
              </span>
              {vendor.isCustom ? (
                <Badge
                  variant="secondary"
                  className="h-4 shrink-0 px-1.5 text-[10px] font-normal"
                >
                  Custom
                </Badge>
              ) : null}
              {kinds.map((kind) => {
                const kindConnected = isKindConnected(vendor, kind)
                return (
                  <Badge
                    key={kind}
                    variant="outline"
                    className={cn(
                      "h-4 shrink-0 gap-1 px-1.5 text-[10px] font-normal",
                      kindConnected
                        ? "border-emerald-500/40 text-foreground"
                        : "text-muted-foreground"
                    )}
                  >
                    {kindConnected ? (
                      <span
                        className="size-1.5 rounded-full bg-emerald-500"
                        aria-hidden="true"
                      />
                    ) : null}
                    {AUTH_KIND_LABELS[kind]}
                  </Badge>
                )
              })}
            </span>
            <span className="mt-1 truncate text-xs text-muted-foreground">
              {subtitle}
            </span>
          </span>
          <span className="shrink-0 pl-2">
            {connected ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    className="flex size-8 items-center justify-center text-emerald-600 dark:text-emerald-400"
                    aria-label="Connected"
                  >
                    <Check className="size-4" />
                  </span>
                </TooltipTrigger>
                <TooltipContent side="left">
                  <p>{summary.join(" · ")}</p>
                </TooltipContent>
              </Tooltip>
            ) : (
              <span
                className="flex size-8 items-center justify-center rounded-md border border-border/70 bg-background text-muted-foreground transition-colors group-hover:border-foreground/30 group-hover:text-foreground"
                aria-hidden="true"
              >
                <Plus className="size-4" />
              </span>
            )}
          </span>
        </button>
        <RowMenu>
          <RowMenuButton className="shrink-0 opacity-0 group-hover/item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
          <RowMenuContent>
            <RowMenuItem onSelect={onOpen}>Open integration</RowMenuItem>
          </RowMenuContent>
        </RowMenu>
      </div>
    </RowMenuTarget>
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
 * A vendor's connections in a non-modal sheet on the left edge, so the grid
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
  const workspaceMcpIds = useMemo(
    () => new Set(shown?.workspaceMcpServers.map((server) => server.id) ?? []),
    [shown]
  )
  const hasWorkspaceServers = (shown?.workspaceMcpServers.length ?? 0) > 0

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
              <span className="flex size-9 shrink-0 items-center justify-center rounded-lg border border-border/60 bg-background">
                <VendorIcon vendor={shown} className="size-5 rounded-sm" />
              </span>
              <div className="flex min-w-0 flex-col">
                <div className="flex items-center gap-1.5">
                  <SheetTitle className="truncate text-sm font-medium">
                    {shown.name}
                  </SheetTitle>
                  {shown.isCustom ? (
                    <Badge
                      variant="secondary"
                      className="h-4 shrink-0 px-1.5 text-[10px] font-normal"
                    >
                      Custom
                    </Badge>
                  ) : null}
                </div>
                <SheetDescription className="truncate text-xs">
                  {shown.isCustom
                    ? tileDescription(shown)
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
                      showWorkspaceServers={hasWorkspaceServers}
                      workspaceServerIds={
                        hasWorkspaceServers ? workspaceMcpIds : undefined
                      }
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
