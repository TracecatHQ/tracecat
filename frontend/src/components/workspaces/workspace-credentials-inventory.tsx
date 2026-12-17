"use client"

import {
  AlertTriangleIcon,
  ChevronRight,
  KeyRoundIcon,
  Layers2Icon,
  Link2,
  SquareAsterisk,
} from "lucide-react"
import { useMemo, useState } from "react"
import type { SecretDefinition } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  FilterResetButton,
  IconFilterSelect,
} from "@/components/dashboard/list-controls"
import { SecretIcon } from "@/components/icons"
import {
  ListEmptyState,
  splitEmptyMessage,
} from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import { AlertNotification } from "@/components/notifications"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import { builtinSecretGap } from "@/components/onboarding/setup-tracecat-model"
import { providerForSource } from "@/components/organization/secret-store-providers"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import {
  Item,
  ItemActions,
  ItemContent,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item"
import { ScrollArea } from "@/components/ui/scroll-area"
import { CreateCredentialDialog } from "@/components/workspaces/create-credential-dialog"
import {
  buildCredentialGroups,
  type CredentialConnectionFilter,
  type CredentialSecretTypeFilter,
  credentialSecretTypeLabels,
  normalizeSecretEnvironment,
  workspaceSecretTypeLabels,
} from "@/components/workspaces/credentials-utils"
import {
  DeleteSecretAlertDialog,
  DeleteSecretAlertDialogTrigger,
} from "@/components/workspaces/delete-workspace-secret"
import { EditSecretReferenceDialog } from "@/components/workspaces/edit-secret-reference-dialog"
import {
  EditCredentialsDialog,
  EditCredentialsDialogTrigger,
} from "@/components/workspaces/edit-workspace-secret"
import {
  type SecretReferenceCheck,
  SecretReferenceCheckButton,
  SecretReferenceCheckHint,
  SecretReferenceCheckScope,
} from "@/components/workspaces/secret-reference-check-button"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { useContentPack } from "@/hooks/use-content-pack"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useManagedResources } from "@/hooks/use-managed-resources"
import {
  useSecretDefinitions,
  useWorkspaceSecrets,
  type WorkspaceSecretListItem,
} from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const SECRET_TYPE_OPTIONS: Array<{
  value: CredentialSecretTypeFilter
  label: string
}> = [
  { value: "all", label: "All" },
  ...Object.entries(workspaceSecretTypeLabels).map(([value, label]) => ({
    value: value as CredentialSecretTypeFilter,
    label,
  })),
]

const CONNECTION_OPTIONS: Array<{
  value: CredentialConnectionFilter
  label: string
}> = [
  { value: "all", label: "All" },
  { value: "connected", label: "Connected" },
  { value: "not_connected", label: "Not connected" },
]

/** Props for {@link WorkspaceCredentialsInventory}. */
export interface WorkspaceCredentialsInventoryProps {
  /**
   * `custom` lists only credentials a user created under their own name;
   * the default lists those together with every built-in credential.
   */
  scope?: "all" | "custom"
  /** Limit the list to these credential names. */
  names?: ReadonlySet<string>
  /** Render as a section of another surface: no search header, rows expanded. */
  embedded?: boolean
}

/** Workspace credentials grouped by name, with their environments. */
export function WorkspaceCredentialsInventory({
  scope = "all",
  names,
  embedded = false,
}: WorkspaceCredentialsInventoryProps = {}) {
  const workspaceId = useWorkspaceId()
  const {
    secretDefinitions,
    secretDefinitionsIsLoading,
    secretDefinitionsError,
  } = useSecretDefinitions(workspaceId)
  const { secrets, secretsIsLoading, secretsError } =
    useWorkspaceSecrets(workspaceId)
  const { hasEntitlement } = useEntitlements()
  const externalSecretStoresEnabled = hasEntitlement("external_secret_stores")
  const builtinEnabled = useBuiltinContentPackEnabled()
  const canUpdateSecrets = useScopeCheck("secret:update") === true
  const canDeleteSecrets = useScopeCheck("secret:delete") === true
  const canCreateSecrets = useScopeCheck("secret:create") === true
  const canUpdateVariables = useScopeCheck("variable:update") === true
  const canCreateVariables = useScopeCheck("variable:create") === true
  const canFinishBuiltinSetup =
    builtinEnabled &&
    canCreateSecrets &&
    canUpdateSecrets &&
    canCreateVariables &&
    canUpdateVariables
  // Managed secrets keep values editable but cannot be deleted.
  const { isManaged } = useManagedResources(workspaceId)
  // Built-in connections: show what Getting started still needs.
  const { contentPack } = useContentPack(workspaceId, {
    enabled: builtinEnabled,
  })
  const { open: openSetup } = useSetupTracecat()
  const [searchQuery, setSearchQuery] = useState("")
  const [connectionFilter, setConnectionFilter] =
    useState<CredentialConnectionFilter>("all")
  const [environmentFilter, setEnvironmentFilter] = useState("all")
  const [secretTypeFilter, setSecretTypeFilter] =
    useState<CredentialSecretTypeFilter>("all")
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>(
    {}
  )
  const [selectedSecret, setSelectedSecret] =
    useState<WorkspaceSecretListItem | null>(null)
  const [editingExternalSecret, setEditingExternalSecret] =
    useState<WorkspaceSecretListItem | null>(null)
  const [activeTemplate, setActiveTemplate] = useState<SecretDefinition | null>(
    null
  )

  const allSecrets = secrets ?? []
  const allSecretDefinitions = secretDefinitions ?? []

  const credentialGroups = useMemo(
    () => buildCredentialGroups(allSecretDefinitions, allSecrets),
    [allSecretDefinitions, allSecrets]
  )

  const availableEnvironments = useMemo(
    () =>
      Array.from(
        new Set(
          allSecrets.map((secret) =>
            normalizeSecretEnvironment(secret.environment)
          )
        )
      ).sort((a, b) => a.localeCompare(b)),
    [allSecrets]
  )

  const corruptedSecrets = useMemo(
    () => allSecrets.filter((secret) => secret.is_corrupted),
    [allSecrets]
  )

  const filteredGroups = useMemo(() => {
    const normalizedSearch = searchQuery.trim().toLowerCase()

    return credentialGroups.filter((group) => {
      if (scope === "custom" && group.isPrebuilt) return false
      if (names && !names.has(group.name)) return false
      const matchesSearch =
        normalizedSearch.length === 0 ||
        group.name.toLowerCase().includes(normalizedSearch)
      const matchesConnection =
        connectionFilter === "all"
          ? true
          : connectionFilter === "connected"
            ? group.isConnected
            : !group.isConnected
      const matchesEnvironment =
        environmentFilter === "all"
          ? true
          : group.environments.includes(environmentFilter)
      const matchesSecretType =
        secretTypeFilter === "all" ||
        group.secretTypes.includes(secretTypeFilter)

      return (
        matchesSearch &&
        matchesConnection &&
        matchesEnvironment &&
        matchesSecretType
      )
    })
  }, [
    connectionFilter,
    credentialGroups,
    environmentFilter,
    names,
    scope,
    searchQuery,
    secretTypeFilter,
  ])

  const environmentOptions = [
    { value: "all", label: "All" },
    ...availableEnvironments.map((environment) => ({
      value: environment,
      label: environment,
    })),
  ]
  const hasActiveFilters =
    searchQuery.trim().length > 0 ||
    connectionFilter !== "all" ||
    environmentFilter !== "all" ||
    secretTypeFilter !== "all"

  let emptyMessage = "No credentials found matching your criteria."
  if (scope === "custom" && allSecrets.length === 0) {
    emptyMessage =
      "No credentials yet. Create one to store your own keys and tokens."
  } else if (
    scope === "custom" &&
    credentialGroups.every((g) => g.isPrebuilt)
  ) {
    emptyMessage =
      "No credentials of your own yet. Credentials for built-in tools are under Integrations."
  }

  if (secretDefinitionsIsLoading || secretsIsLoading) {
    return <CenteredSpinner />
  }

  if (secretDefinitionsError || secretsError) {
    return (
      <AlertNotification
        level="error"
        message={
          secretDefinitionsError?.message ||
          secretsError?.message ||
          "Error loading credentials."
        }
      />
    )
  }

  return (
    <>
      <DeleteSecretAlertDialog
        selectedSecret={selectedSecret}
        setSelectedSecret={setSelectedSecret}
      >
        <EditCredentialsDialog
          selectedSecret={selectedSecret}
          setSelectedSecret={setSelectedSecret}
        >
          <div className="flex h-full min-h-0 flex-col">
            {embedded ? null : (
              <>
                <PageToolbar
                  actions={
                    <span className="text-xs text-muted-foreground">
                      {filteredGroups.length}{" "}
                      {filteredGroups.length === 1
                        ? "credential"
                        : "credentials"}
                    </span>
                  }
                >
                  <ListHeaderSearch
                    placeholder="Search credentials..."
                    value={searchQuery}
                    onChange={(event) => setSearchQuery(event.target.value)}
                  />
                </PageToolbar>
                <PageFilterBar>
                  {/* Every user-created credential is connected, so that
                      filter says nothing there. */}
                  {scope === "custom" ? null : (
                    <IconFilterSelect
                      label="Connection"
                      icon={Link2}
                      value={connectionFilter}
                      options={CONNECTION_OPTIONS}
                      onChange={setConnectionFilter}
                      showLabelWhenValue="all"
                    />
                  )}
                  <IconFilterSelect
                    label="Environment"
                    icon={Layers2Icon}
                    value={environmentFilter}
                    options={environmentOptions}
                    onChange={setEnvironmentFilter}
                    showLabelWhenValue="all"
                  />
                  <IconFilterSelect
                    label="Type"
                    icon={KeyRoundIcon}
                    value={secretTypeFilter}
                    options={SECRET_TYPE_OPTIONS}
                    onChange={setSecretTypeFilter}
                    showLabelWhenValue="all"
                  />
                  {hasActiveFilters ? (
                    <FilterResetButton
                      onReset={() => {
                        setSearchQuery("")
                        setConnectionFilter("all")
                        setEnvironmentFilter("all")
                        setSecretTypeFilter("all")
                      }}
                    />
                  ) : null}
                </PageFilterBar>
              </>
            )}

            {corruptedSecrets.length > 0 ? (
              <Alert className="mx-3 my-3 w-auto shrink-0">
                <AlertTriangleIcon className="size-4 !text-amber-600" />
                <AlertTitle>Some secrets could not be decrypted</AlertTitle>
                <AlertDescription>
                  Failed to decrypt key names and values for{" "}
                  {corruptedSecrets.map((secret) => secret.name).join(", ")}.
                  Secret names are still available, but you must re-enter all
                  key names and values to recover these secrets. For SSH keys,
                  delete and recreate the secret.
                </AlertDescription>
              </Alert>
            ) : null}

            <ScrollArea className="flex-1 min-h-0 [&>[data-radix-scroll-area-viewport]]:[scrollbar-width:none] [&>[data-radix-scroll-area-viewport]::-webkit-scrollbar]:hidden [&>[data-orientation=vertical]]:!hidden [&>[data-orientation=horizontal]]:!hidden">
              <div className="w-full pb-10">
                {filteredGroups.map((group) => {
                  const isExpandable = group.secrets.length > 0
                  const isExpanded = expandedGroups[group.name] ?? embedded
                  const builtinGap = group.isConnected
                    ? builtinSecretGap(contentPack, group.name)
                    : null

                  return (
                    <Collapsible
                      key={group.name}
                      open={isExpanded}
                      onOpenChange={(nextOpen) =>
                        setExpandedGroups((prev) => ({
                          ...prev,
                          [group.name]: nextOpen,
                        }))
                      }
                    >
                      <div className="border-b border-border/50">
                        <div
                          className={cn(
                            "flex items-center gap-2 px-3 py-1.5 transition-colors",
                            isExpandable && "hover:bg-muted/50"
                          )}
                        >
                          {isExpandable ? (
                            <CollapsibleTrigger asChild>
                              <button
                                type="button"
                                className="flex min-w-0 flex-1 items-center gap-2 text-left [&[data-state=open]_.chevron]:rotate-90"
                              >
                                <div className="flex h-7 w-7 shrink-0 items-center justify-center">
                                  <ChevronRight className="chevron size-4 text-muted-foreground transition-transform duration-200" />
                                </div>
                                <CredentialGroupContent
                                  name={group.name}
                                  actions={group.template?.actions}
                                  label={
                                    credentialSecretTypeLabels[
                                      group.secretType
                                    ] ?? "Credential"
                                  }
                                  environments={group.environments}
                                  isConnected={group.isConnected}
                                  statusLabel={builtinGap?.label}
                                  connectedHoverCard={
                                    <ConnectedEnvironmentsHoverCard
                                      groupName={group.name}
                                      environments={group.environments}
                                      isConnected={group.isConnected}
                                    />
                                  }
                                />
                              </button>
                            </CollapsibleTrigger>
                          ) : (
                            <>
                              <div className="flex h-7 w-7 shrink-0 items-center justify-center" />
                              <div className="min-w-0 flex-1">
                                <CredentialGroupContent
                                  name={group.name}
                                  actions={group.template?.actions}
                                  label={
                                    credentialSecretTypeLabels[
                                      group.secretType
                                    ] ?? "Credential"
                                  }
                                  environments={group.environments}
                                  isConnected={group.isConnected}
                                  statusLabel={builtinGap?.label}
                                  connectedHoverCard={
                                    <ConnectedEnvironmentsHoverCard
                                      groupName={group.name}
                                      environments={group.environments}
                                      isConnected={group.isConnected}
                                    />
                                  }
                                />
                              </div>
                            </>
                          )}

                          <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 pl-3">
                            {builtinGap && canFinishBuiltinSetup ? (
                              <Button
                                variant="outline"
                                size="sm"
                                className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:bg-muted"
                                aria-label={`Finish ${builtinGap.connectionName} setup in Getting started`}
                                onClick={(event) => {
                                  event.stopPropagation()
                                  openSetup("tools", builtinGap.connectionId)
                                }}
                              >
                                Finish setup
                              </Button>
                            ) : null}
                            {group.template ? (
                              <Button
                                variant="outline"
                                size="sm"
                                className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:bg-muted"
                                onClick={(event) => {
                                  event.stopPropagation()
                                  setActiveTemplate(group.template)
                                }}
                              >
                                Configure
                              </Button>
                            ) : null}
                          </ItemActions>
                        </div>

                        {isExpandable ? (
                          <CollapsibleContent>
                            <div className="divide-y divide-border/50">
                              {group.secrets.map((secret) => {
                                const provider = providerForSource(
                                  secret.source
                                )
                                const isExternal = provider !== null
                                const renderItem = (
                                  check: SecretReferenceCheck | null
                                ) => (
                                  <Item
                                    key={secret.id}
                                    variant="default"
                                    size="sm"
                                    className="w-full flex-nowrap rounded-none border-none px-3 py-1.5 pl-12 text-left"
                                  >
                                    <ItemMedia className="translate-y-0 self-center">
                                      {provider ? (
                                        <span
                                          role="img"
                                          aria-label={provider.label}
                                        >
                                          <provider.Icon className="size-6 rounded" />
                                        </span>
                                      ) : (
                                        <SecretIcon
                                          secretName={group.name}
                                          actions={group.template?.actions}
                                          className="size-6 rounded"
                                        />
                                      )}
                                    </ItemMedia>
                                    <ItemContent className="min-w-0 gap-1">
                                      <ItemTitle className="flex w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                                        <span className="truncate font-medium">
                                          {normalizeSecretEnvironment(
                                            secret.environment
                                          )}
                                        </span>
                                        {isExternal &&
                                          secret.keys.map((key) => (
                                            <Badge
                                              key={`${secret.id}-${key}`}
                                              variant="secondary"
                                              className="font-mono text-[10px]"
                                            >
                                              {key}
                                            </Badge>
                                          ))}
                                        <ManagedResourceStatus
                                          resourceType="secret_metadata"
                                          id={secret.id}
                                          name={secret.name}
                                          showDetach
                                        />
                                        {secret.is_corrupted ? (
                                          <Badge
                                            variant="secondary"
                                            className="text-[10px] text-amber-700"
                                          >
                                            Reconfigure required
                                          </Badge>
                                        ) : null}
                                        {isExternal && !secret.store_id ? (
                                          <Badge
                                            variant="secondary"
                                            className="text-[10px] text-amber-700"
                                          >
                                            Choose a store
                                          </Badge>
                                        ) : null}
                                      </ItemTitle>
                                      {isExternal ? (
                                        <p
                                          className="truncate text-xs text-muted-foreground"
                                          title={
                                            secret.remote_reference ?? undefined
                                          }
                                        >
                                          {secret.store_name ?? "No store"}
                                          {" · "}
                                          <code className="font-mono text-[11px]">
                                            {secret.remote_reference}
                                          </code>
                                        </p>
                                      ) : (
                                        <div className="flex flex-wrap gap-1">
                                          {secret.keys.length > 0 ? (
                                            secret.keys.map((key) => (
                                              <Badge
                                                key={`${secret.id}-${key}`}
                                                variant="secondary"
                                                className="font-mono text-[10px]"
                                              >
                                                {key}
                                              </Badge>
                                            ))
                                          ) : (
                                            <span className="text-xs text-muted-foreground">
                                              No keys available
                                            </span>
                                          )}
                                        </div>
                                      )}
                                      {check && (
                                        <SecretReferenceCheckHint
                                          state={check.state}
                                        />
                                      )}
                                    </ItemContent>
                                    <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 self-start pl-3">
                                      {check && (
                                        <SecretReferenceCheckButton
                                          state={check.state}
                                          onCheck={check.run}
                                        />
                                      )}
                                      {isExternal
                                        ? externalSecretStoresEnabled &&
                                          canUpdateSecrets && (
                                            <Button
                                              variant="outline"
                                              size="sm"
                                              className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:bg-muted"
                                              onClick={(event) => {
                                                event.stopPropagation()
                                                setEditingExternalSecret(secret)
                                              }}
                                            >
                                              Edit
                                            </Button>
                                          )
                                        : canUpdateSecrets && (
                                            <EditCredentialsDialogTrigger
                                              asChild
                                            >
                                              <Button
                                                variant="outline"
                                                size="sm"
                                                className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:bg-muted"
                                                onClick={(event) => {
                                                  event.stopPropagation()
                                                  setSelectedSecret(secret)
                                                }}
                                              >
                                                Edit
                                              </Button>
                                            </EditCredentialsDialogTrigger>
                                          )}
                                      {canDeleteSecrets && (
                                        <DeleteSecretAlertDialogTrigger asChild>
                                          <Button
                                            variant="outline"
                                            size="sm"
                                            disabled={isManaged(
                                              "secret_metadata",
                                              secret.id
                                            )}
                                            className="h-6 border-input bg-background px-2.5 text-[11px] text-foreground hover:border-destructive hover:bg-destructive hover:text-destructive-foreground"
                                            onClick={(event) => {
                                              event.stopPropagation()
                                              setSelectedSecret(secret)
                                            }}
                                          >
                                            Delete
                                          </Button>
                                        </DeleteSecretAlertDialogTrigger>
                                      )}
                                    </ItemActions>
                                  </Item>
                                )
                                if (
                                  !isExternal ||
                                  !externalSecretStoresEnabled ||
                                  !secret.store_id
                                ) {
                                  return renderItem(null)
                                }
                                return (
                                  <SecretReferenceCheckScope
                                    // Editing the reference clears a stale result.
                                    key={
                                      editingExternalSecret?.id === secret.id
                                        ? `${secret.id}-editing`
                                        : secret.id
                                    }
                                    workspaceId={workspaceId}
                                    secretId={secret.id}
                                    source={secret.source}
                                  >
                                    {renderItem}
                                  </SecretReferenceCheckScope>
                                )
                              })}
                            </div>
                          </CollapsibleContent>
                        ) : null}
                      </div>
                    </Collapsible>
                  )
                })}
              </div>

              {filteredGroups.length === 0 ? (
                <ListEmptyState
                  icon={KeyRoundIcon}
                  {...splitEmptyMessage(emptyMessage)}
                />
              ) : null}
            </ScrollArea>
          </div>
        </EditCredentialsDialog>
      </DeleteSecretAlertDialog>

      {editingExternalSecret && (
        <EditSecretReferenceDialog
          key={editingExternalSecret.id}
          secret={editingExternalSecret}
          onClose={() => setEditingExternalSecret(null)}
        />
      )}
      <CreateCredentialDialog
        open={Boolean(activeTemplate)}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) {
            setActiveTemplate(null)
          }
        }}
        template={activeTemplate}
      />
    </>
  )
}

function ConnectedEnvironmentsHoverCard({
  groupName,
  environments,
  isConnected,
}: {
  groupName: string
  environments: string[]
  isConnected: boolean
}) {
  if (!isConnected) {
    return null
  }

  return (
    <HoverCard openDelay={100} closeDelay={100}>
      <HoverCardTrigger asChild>
        <span
          role="img"
          className="flex items-center justify-center"
          aria-label={`View configured environments for ${groupName}`}
          onClick={(event) => event.stopPropagation()}
        >
          <SquareAsterisk className="icon-success size-3.5" />
        </span>
      </HoverCardTrigger>
      <HoverCardContent
        className="w-auto max-w-[240px] p-3"
        align="start"
        side="top"
        sideOffset={6}
      >
        <div className="space-y-2 text-xs">
          <div className="font-medium text-foreground">
            Configured environments
          </div>
          <div className="flex flex-wrap gap-1">
            {environments.map((environment) => (
              <Badge
                key={environment}
                variant="secondary"
                className="text-[10px]"
              >
                {environment}
              </Badge>
            ))}
          </div>
        </div>
      </HoverCardContent>
    </HoverCard>
  )
}

function CredentialGroupContent({
  name,
  actions,
  label,
  environments,
  isConnected,
  statusLabel,
  connectedHoverCard,
}: {
  name: string
  actions?: string[]
  label: string
  environments: string[]
  isConnected: boolean
  /** Overrides "Connected", e.g. "Needs URL" for an incomplete built-in connection. */
  statusLabel?: string
  connectedHoverCard?: React.ReactNode
}) {
  let status = isConnected ? "Connected" : "Not connected"
  if (statusLabel) status = statusLabel
  return (
    <Item className="w-full flex-nowrap rounded-none border-none px-0 py-0">
      <ItemMedia className="translate-y-0 self-center">
        <SecretIcon
          secretName={name}
          actions={actions}
          className="size-6 rounded"
        />
      </ItemMedia>
      <ItemContent className="min-w-0 gap-0">
        <ItemTitle className="flex w-full min-w-0 items-center gap-2 text-xs">
          <span className="min-w-0 truncate">{name}</span>
          {connectedHoverCard}
          <span className="text-xs text-muted-foreground">{label}</span>
        </ItemTitle>
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <span className={cn(statusLabel && "text-foreground")}>{status}</span>
          {environments.length > 0 ? (
            <span>{environments.length} environment(s)</span>
          ) : null}
        </div>
      </ItemContent>
    </Item>
  )
}
