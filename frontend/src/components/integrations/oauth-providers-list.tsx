"use client"

import { Loader2, RotateCcw, SquareAsterisk, TriangleAlert } from "lucide-react"
import { useRouter, useSearchParams } from "next/navigation"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import type { IntegrationStatus, OAuthGrantType } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ConfirmDestructiveDialog } from "@/components/confirm-destructive-dialog"
import { ProviderIcon } from "@/components/icons"
import { OAuthIntegrationDetailsDialog } from "@/components/integrations/oauth-integration-details-dialog"
import { OAuthIntegrationDialog } from "@/components/integrations/oauth-integration-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Item,
  ItemActions,
  ItemContent,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  useConnectProvider,
  useDeleteProvider,
  useDisconnectProvider,
  useTestProvider,
} from "@/hooks/use-integration-actions"
import { useIntegrations } from "@/lib/hooks"
import { isCustomOAuthProvider, isMcpProvider } from "@/lib/integrations"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

type IntegrationItem = {
  type: "oauth"
  id: string
  name: string
  description: string
  enabled: boolean
  integration_status: IntegrationStatus
  grant_type: OAuthGrantType
  requires_config: boolean
}

const displayStatus = (status: IntegrationStatus) =>
  status === "configured" ? "not_configured" : status

const GRANT_TYPE_LABELS: Record<OAuthGrantType, string> = {
  authorization_code: "Delegated user",
  client_credentials: "Service account",
}

function parseGrantType(
  value: string | null | undefined
): OAuthGrantType | null {
  if (value === "authorization_code" || value === "client_credentials") {
    return value
  }
  return null
}

function getIntegrationStatus(item: IntegrationItem): IntegrationStatus {
  return displayStatus(item.integration_status)
}

/** Props for {@link OAuthProvidersList}. */
export interface OAuthProvidersListProps {
  /** Limit the list to these provider IDs. */
  providerIds?: ReadonlySet<string>
}

/**
 * OAuth providers with their connection state and connect, reconnect,
 * disconnect and delete actions. Also handles the `connect` and `grant_type`
 * query parameters that deep-link into a provider's setup.
 */
export function OAuthProvidersList({ providerIds }: OAuthProvidersListProps) {
  const workspaceId = useWorkspaceId()
  const canReadIntegrations = useScopeCheck("integration:read")
  const canUpdateIntegrations = useScopeCheck("integration:update")
  const canMutateIntegrations = canUpdateIntegrations === true
  const canDeleteIntegrations = useScopeCheck("integration:delete")
  const canDelete = canDeleteIntegrations === true
  const router = useRouter()
  const searchParams = useSearchParams()
  const [activeOAuthProvider, setActiveOAuthProvider] = useState<{
    providerId: string
    grantType: OAuthGrantType
  } | null>(null)
  const [detailsProvider, setDetailsProvider] = useState<{
    providerId: string
    grantType: OAuthGrantType
  } | null>(null)
  const [disconnectTarget, setDisconnectTarget] = useState<{
    providerId: string
    grantType: OAuthGrantType
    name: string
  } | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<{
    providerId: string
    grantType: OAuthGrantType
    name: string
  } | null>(null)
  const lastHandledConnectRef = useRef<string | null>(null)

  const { providers, providersIsLoading, providersError } =
    useIntegrations(workspaceId)

  const connectProviderMutation = useConnectProvider(workspaceId)
  const disconnectProviderMutation = useDisconnectProvider(workspaceId)
  const deleteProviderMutation = useDeleteProvider(workspaceId)
  const testConnectionMutation = useTestProvider(workspaceId)

  const allIntegrations = useMemo<IntegrationItem[]>(() => {
    return (
      providers
        ?.filter((provider) => !isMcpProvider(provider.id))
        .map<IntegrationItem>((provider) => ({
          type: "oauth" as const,
          id: provider.id,
          name: provider.name,
          description: provider.description,
          enabled: provider.enabled,
          integration_status: provider.integration_status,
          grant_type: provider.grant_type,
          requires_config: provider.requires_config,
        })) ?? []
    )
  }, [providers])

  const filteredIntegrations = useMemo(() => {
    const filtered = allIntegrations.filter(
      (item) => providerIds === undefined || providerIds.has(item.id)
    )

    return [...filtered].sort((a, b) => {
      const aStatus = getIntegrationStatus(a)
      const bStatus = getIntegrationStatus(b)

      const statusOrder: Record<IntegrationStatus, number> = {
        reauth_required: 0,
        connected: 0,
        not_configured: 1,
        configured: 1,
      }

      const aOrder = statusOrder[aStatus] ?? 1
      const bOrder = statusOrder[bStatus] ?? 1

      if (aOrder !== bOrder) {
        return aOrder - bOrder
      }

      if (a.enabled !== b.enabled) {
        return a.enabled ? -1 : 1
      }

      return a.name.localeCompare(b.name)
    })
  }, [allIntegrations, providerIds])

  const connectParam = searchParams?.get("connect")
  const connectGrantType = parseGrantType(searchParams?.get("grant_type"))

  useEffect(() => {
    if (!connectParam) {
      lastHandledConnectRef.current = null
    }
  }, [connectParam])

  const clearConnectParams = useCallback(() => {
    const params = new URLSearchParams(searchParams?.toString() || "")
    params.delete("connect")
    params.delete("grant_type")
    const query = params.toString()
    router.replace(
      `/workspaces/${workspaceId}/integrations${query ? `?${query}` : ""}`
    )
  }, [router, searchParams, workspaceId])

  const setConnectParams = useCallback(
    (providerId: string, grantType: OAuthGrantType) => {
      const params = new URLSearchParams(searchParams?.toString() || "")
      params.set("connect", providerId)
      params.set("grant_type", grantType)
      router.replace(
        `/workspaces/${workspaceId}/integrations?${params.toString()}`
      )
    },
    [router, searchParams, workspaceId]
  )

  const handleOpenOAuthModal = useCallback(
    (providerId: string, grantType: OAuthGrantType) => {
      setActiveOAuthProvider({ providerId, grantType })
      setConnectParams(providerId, grantType)
    },
    [setConnectParams]
  )

  const handleOAuthDialogOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) {
        setActiveOAuthProvider(null)
        clearConnectParams()
      }
    },
    [clearConnectParams]
  )

  const handleDirectConnect = useCallback(
    (providerId: string, grantType: OAuthGrantType) => {
      if (grantType === "authorization_code") {
        connectProviderMutation.mutate({ providerId })
      } else {
        testConnectionMutation.mutate({ providerId, grantType })
      }
    },
    [connectProviderMutation, testConnectionMutation]
  )

  useEffect(() => {
    if (!canMutateIntegrations) {
      return
    }
    if (!connectParam || !providers) {
      return
    }

    const handleKey = `${connectParam}:${connectGrantType ?? ""}`
    if (lastHandledConnectRef.current === handleKey) {
      return
    }

    const provider = providers.find(
      (item) =>
        item.id === connectParam &&
        (connectGrantType == null || item.grant_type === connectGrantType)
    )
    if (!provider) {
      lastHandledConnectRef.current = handleKey
      return
    }

    lastHandledConnectRef.current = handleKey

    if (provider.requires_config) {
      handleOpenOAuthModal(provider.id, provider.grant_type)
      return
    }

    handleDirectConnect(provider.id, provider.grant_type)
    clearConnectParams()
  }, [
    canMutateIntegrations,
    clearConnectParams,
    connectGrantType,
    connectParam,
    handleDirectConnect,
    handleOpenOAuthModal,
    providers,
  ])

  const handleReconnect = useCallback(
    (providerId: string, grantType: OAuthGrantType) => {
      handleDirectConnect(providerId, grantType)
    },
    [handleDirectConnect]
  )

  if (
    canReadIntegrations === undefined ||
    canUpdateIntegrations === undefined ||
    providersIsLoading
  ) {
    return <CenteredSpinner />
  }

  if (!canReadIntegrations) {
    return null
  }
  if (providersError) {
    return <div>Error: {providersError.message}</div>
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Integrations List */}
      <ScrollArea className="flex-1 min-h-0 [&>[data-radix-scroll-area-viewport]]:[scrollbar-width:none] [&>[data-radix-scroll-area-viewport]::-webkit-scrollbar]:hidden [&>[data-orientation=vertical]]:!hidden [&>[data-orientation=horizontal]]:!hidden">
        <div className="w-full pb-10">
          <div className="divide-y divide-border/50">
            {filteredIntegrations.map((item) => {
              const status = getIntegrationStatus(item)
              const isConnected = item.integration_status === "connected"
              const needsReauth = item.integration_status === "reauth_required"
              const isConfigured = status === "connected"
              const isClickable =
                isConnected ||
                needsReauth ||
                (canMutateIntegrations && item.requires_config && item.enabled)
              const isDisabled = !item.enabled
              const showConnect = canMutateIntegrations && !isConnected
              const showDisconnect = canMutateIntegrations && isConnected
              const isConnecting =
                (connectProviderMutation.isPending &&
                  connectProviderMutation.variables?.providerId === item.id) ||
                (testConnectionMutation.isPending &&
                  testConnectionMutation.variables?.providerId === item.id)
              const isDisconnecting =
                disconnectProviderMutation.isPending &&
                disconnectProviderMutation.variables?.providerId === item.id
              const isCustom = isCustomOAuthProvider(item.id)
              const showDelete = canDelete && isCustom
              const isDeleting =
                deleteProviderMutation.isPending &&
                deleteProviderMutation.variables?.providerId === item.id
              const typeLabel = GRANT_TYPE_LABELS[item.grant_type]

              return (
                <Item
                  key={`${item.id}-${item.grant_type}`}
                  variant="default"
                  size="sm"
                  className={cn(
                    "w-full flex-nowrap rounded-none border-none px-3 py-1.5 text-left transition-colors hover:bg-muted/50",
                    isClickable && "cursor-pointer",
                    !isClickable && "cursor-default"
                  )}
                  onClick={() => {
                    if (isConnected || needsReauth) {
                      setDetailsProvider({
                        providerId: item.id,
                        grantType: item.grant_type,
                      })
                      return
                    }
                    if (item.requires_config && item.enabled) {
                      if (!canMutateIntegrations) {
                        return
                      }
                      handleOpenOAuthModal(item.id, item.grant_type)
                    }
                  }}
                >
                  <ItemMedia className="translate-y-0 self-center">
                    <ProviderIcon
                      providerId={item.id}
                      className="size-6 rounded"
                    />
                  </ItemMedia>
                  <ItemContent className="min-w-0 gap-0">
                    <ItemTitle className="flex w-full min-w-0 items-center gap-2 text-xs">
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="min-w-0 truncate">
                              {item.name}
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>{item.name}</p>
                          </TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                      <span className="text-xs text-muted-foreground">
                        {typeLabel}
                      </span>
                    </ItemTitle>
                  </ItemContent>
                  <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 pl-3">
                    {needsReauth ? (
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Badge
                              variant="outline"
                              className="h-5 shrink-0 gap-1 border-amber-300 bg-amber-50 px-1.5 text-[10px] font-medium text-amber-700"
                            >
                              <TriangleAlert className="size-3" />
                              Reconnect required
                            </Badge>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>
                              The access token expired and no refresh token is
                              available. Reconnect to restore this integration.
                            </p>
                          </TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    ) : null}
                    {isConfigured ? (
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="flex h-6 w-6 items-center justify-center">
                              <SquareAsterisk className="icon-success size-3.5" />
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>Configured</p>
                          </TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    ) : null}
                    {isConnected && canMutateIntegrations && (
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              className="h-6 w-6"
                              aria-label={`Reconnect ${item.name}`}
                              onClick={(event) => {
                                event.stopPropagation()
                                handleReconnect(item.id, item.grant_type)
                              }}
                              disabled={isDisabled || isConnecting}
                            >
                              <RotateCcw className="size-3.5" />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>Reconnect</p>
                          </TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    )}
                    {showConnect && (
                      <>
                        <Button
                          variant="outline"
                          size="sm"
                          className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:bg-muted"
                          onClick={(event) => {
                            event.stopPropagation()
                            if (item.requires_config) {
                              handleOpenOAuthModal(item.id, item.grant_type)
                              return
                            }
                            handleDirectConnect(item.id, item.grant_type)
                          }}
                          disabled={isDisabled || isConnecting}
                        >
                          {isConnecting ? (
                            <Loader2 className="mr-1.5 size-3 animate-spin" />
                          ) : null}
                          {needsReauth ? "Reconnect" : "Connect"}
                        </Button>
                      </>
                    )}
                    {showDisconnect && (
                      <Button
                        variant="outline"
                        size="sm"
                        className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:border-destructive hover:bg-destructive hover:text-destructive-foreground"
                        onClick={(event) => {
                          event.stopPropagation()
                          setDisconnectTarget({
                            providerId: item.id,
                            grantType: item.grant_type,
                            name: item.name,
                          })
                        }}
                        disabled={isDisabled || isDisconnecting}
                      >
                        Disconnect
                      </Button>
                    )}
                    {showDelete && (
                      <Button
                        variant="outline"
                        size="sm"
                        className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:border-destructive hover:bg-destructive hover:text-destructive-foreground"
                        onClick={(event) => {
                          event.stopPropagation()
                          setDeleteTarget({
                            providerId: item.id,
                            grantType: item.grant_type,
                            name: item.name,
                          })
                        }}
                        disabled={isDeleting}
                      >
                        Delete
                      </Button>
                    )}
                  </ItemActions>
                </Item>
              )
            })}
          </div>
        </div>
        {filteredIntegrations.length === 0 && (
          <div className="py-12 text-center">
            <p className="text-sm text-muted-foreground">No OAuth providers.</p>
          </div>
        )}
      </ScrollArea>
      {activeOAuthProvider && (
        <OAuthIntegrationDialog
          open={Boolean(activeOAuthProvider)}
          onOpenChange={handleOAuthDialogOpenChange}
          providerId={activeOAuthProvider.providerId}
          grantType={activeOAuthProvider.grantType}
        />
      )}
      {detailsProvider && (
        <OAuthIntegrationDetailsDialog
          open={Boolean(detailsProvider)}
          onOpenChange={(nextOpen) => {
            if (!nextOpen) {
              setDetailsProvider(null)
            }
          }}
          providerId={detailsProvider.providerId}
          grantType={detailsProvider.grantType}
          canUpdate={canMutateIntegrations}
          canDelete={canDelete}
        />
      )}
      <ConfirmDestructiveDialog
        open={disconnectTarget !== null}
        onOpenChange={(next) => {
          if (!next) setDisconnectTarget(null)
        }}
        identifier={{
          label: "Provider name",
          value: disconnectTarget?.name ?? "",
        }}
        confirmPhrase={disconnectTarget?.name ?? ""}
        title="Disconnect integration"
        description="Are you sure you want to disconnect this integration?"
        confirmLabel="Disconnect"
        isPending={disconnectProviderMutation.isPending}
        onConfirm={async () => {
          if (!disconnectTarget) return
          await disconnectProviderMutation.mutateAsync({
            providerId: disconnectTarget.providerId,
            grantType: disconnectTarget.grantType,
          })
          setDisconnectTarget(null)
        }}
      />
      <ConfirmDestructiveDialog
        open={deleteTarget !== null}
        onOpenChange={(next) => {
          if (!next) setDeleteTarget(null)
        }}
        identifier={{ label: "Provider name", value: deleteTarget?.name ?? "" }}
        confirmPhrase={deleteTarget?.name ?? ""}
        title="Delete custom provider"
        description="Are you sure you want to delete this provider? This removes the provider definition and any stored credentials or connections."
        confirmLabel="Delete"
        isPending={deleteProviderMutation.isPending}
        onConfirm={async () => {
          if (!deleteTarget) return
          await deleteProviderMutation.mutateAsync({
            providerId: deleteTarget.providerId,
            grantType: deleteTarget.grantType,
          })
          setDeleteTarget(null)
        }}
      />
    </div>
  )
}
