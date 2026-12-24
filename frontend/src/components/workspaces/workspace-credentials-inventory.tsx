"use client"

import {
  AlertTriangleIcon,
  ArrowUpRight,
  ChevronRight,
  KeyRoundIcon,
  Layers2Icon,
  Link2,
  SquareAsterisk,
} from "lucide-react"
import Link from "next/link"
import { useMemo, useState } from "react"
import type { SecretDefinition } from "@/client"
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
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageFilterBar,
  PageToolbar,
} from "@/components/page-toolbar"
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
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { ScrollArea } from "@/components/ui/scroll-area"
import { CreateCredentialDialog } from "@/components/workspaces/create-credential-dialog"
import {
  buildCredentialGroups,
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
import { slackChannelBotAuthLabel } from "@/components/workspaces/slack-channel-bot-auth-notice"
import { useSlackUdfChannelBotAuth } from "@/hooks/use-agent-channel-bots"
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
  value: string
  label: string
}> = Object.entries(workspaceSecretTypeLabels).map(([value, label]) => ({
  value,
  label,
}))

const CONNECTION_OPTIONS: Array<{
  value: string
  label: string
}> = [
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
  const canReadSecrets = useScopeCheck("secret:read") === true
  const canUpdateSecrets = useScopeCheck("secret:update") === true
  const { slackUdfAuth } = useSlackUdfChannelBotAuth(workspaceId, {
    enabled: canReadSecrets && (!names || names.has("slack")),
    source: "secrets",
  })
  const slackChannelBotActive = slackUdfAuth?.is_active === true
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
  const [connectionFilter, setConnectionFilter] = useState<
    MultiFilterState<string>
  >(createEmptyMultiFilter)
  const [environmentFilter, setEnvironmentFilter] = useState<
    MultiFilterState<string>
  >(createEmptyMultiFilter)
  const [secretTypeFilter, setSecretTypeFilter] = useState<
    MultiFilterState<string>
  >(createEmptyMultiFilter)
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

  const credentialGroups = useMemo(() => {
    const groups = buildCredentialGroups(allSecretDefinitions, allSecrets)
    if (!slackChannelBotActive) {
      return groups
    }
    return groups.map((group) => {
      if (group.name !== "slack") {
        return group
      }
      const environments = group.environments.includes("default")
        ? group.environments
        : ["default", ...group.environments]
      return {
        ...group,
        isConnected: true,
        environments,
      }
    })
  }, [allSecretDefinitions, allSecrets, slackChannelBotActive])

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
      const matchesConnection = matchesMultiFilter(
        group.isConnected ? "connected" : "not_connected",
        connectionFilter
      )
      const matchesEnvironment = matchesMultiFilter(
        group.environments,
        environmentFilter
      )
      const matchesSecretType = matchesMultiFilter(
        group.secretTypes,
        secretTypeFilter
      )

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

  const environmentOptions = availableEnvironments.map((environment) => ({
    value: environment,
    label: environment,
  }))
  const hasFilterChips =
    (scope !== "custom" && isMultiFilterActive(connectionFilter)) ||
    isMultiFilterActive(environmentFilter) ||
    isMultiFilterActive(secretTypeFilter)
  const hasActiveFilters = searchQuery.trim().length > 0 || hasFilterChips

  const secretFilterProperties: CaseFilterProperty[] = [
    ...(scope === "custom"
      ? []
      : [
          {
            kind: "multi" as const,
            key: "connection",
            label: "Connection",
            icon: <Link2 className="size-3.5 text-muted-foreground" />,
            options: CONNECTION_OPTIONS,
            value: connectionFilter.values,
            onChange: (values: string[]) =>
              setConnectionFilter((prev) => ({ ...prev, values })),
          },
        ]),
    {
      kind: "multi",
      key: "environment",
      label: "Environment",
      icon: <Layers2Icon className="size-3.5 text-muted-foreground" />,
      options: environmentOptions,
      value: environmentFilter.values,
      onChange: (values) =>
        setEnvironmentFilter((prev) => ({ ...prev, values })),
    },
    {
      kind: "multi",
      key: "type",
      label: "Type",
      icon: <KeyRoundIcon className="size-3.5 text-muted-foreground" />,
      options: SECRET_TYPE_OPTIONS,
      value: secretTypeFilter.values,
      onChange: (values) =>
        setSecretTypeFilter((prev) => ({ ...prev, values })),
    },
  ]

  let emptyMessage = "No secrets found matching your criteria."
  if (scope === "custom" && allSecrets.length === 0) {
    emptyMessage =
      "No secrets yet. Create one to store your own keys and tokens."
  } else if (
    scope === "custom" &&
    credentialGroups.every((g) => g.isPrebuilt)
  ) {
    emptyMessage =
      "No secrets yet. Built-in tool credentials are under Integrations."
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
          "Error loading secrets."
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
                      {filteredGroups.length === 1 ? "secret" : "secrets"}
                    </span>
                  }
                >
                  <ListHeaderSearch
                    placeholder="Search secrets..."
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
                          setConnectionFilter(createEmptyMultiFilter())
                          setEnvironmentFilter(createEmptyMultiFilter())
                          setSecretTypeFilter(createEmptyMultiFilter())
                        }}
                      />
                    ) : undefined
                  }
                >
                  <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                    <legend className="sr-only">Secret filters</legend>
                    {scope !== "custom" &&
                    isMultiFilterActive(connectionFilter) ? (
                      <CaseMultiFilterChip
                        label="Connection"
                        noun="connection"
                        icon={
                          <Link2 className="size-3.5 text-muted-foreground" />
                        }
                        options={CONNECTION_OPTIONS}
                        value={connectionFilter.values}
                        onChange={(values) =>
                          setConnectionFilter((prev) => ({ ...prev, values }))
                        }
                        mode={connectionFilter.mode}
                        onModeChange={(mode) =>
                          setConnectionFilter((prev) => ({ ...prev, mode }))
                        }
                      />
                    ) : null}
                    {isMultiFilterActive(environmentFilter) ? (
                      <CaseMultiFilterChip
                        label="Environment"
                        noun="environment"
                        icon={
                          <Layers2Icon className="size-3.5 text-muted-foreground" />
                        }
                        options={environmentOptions}
                        value={environmentFilter.values}
                        onChange={(values) =>
                          setEnvironmentFilter((prev) => ({ ...prev, values }))
                        }
                        mode={environmentFilter.mode}
                        onModeChange={(mode) =>
                          setEnvironmentFilter((prev) => ({ ...prev, mode }))
                        }
                      />
                    ) : null}
                    {isMultiFilterActive(secretTypeFilter) ? (
                      <CaseMultiFilterChip
                        label="Type"
                        noun="type"
                        icon={
                          <KeyRoundIcon className="size-3.5 text-muted-foreground" />
                        }
                        options={SECRET_TYPE_OPTIONS}
                        value={secretTypeFilter.values}
                        onChange={(values) =>
                          setSecretTypeFilter((prev) => ({ ...prev, values }))
                        }
                        mode={secretTypeFilter.mode}
                        onModeChange={(mode) =>
                          setSecretTypeFilter((prev) => ({ ...prev, mode }))
                        }
                      />
                    ) : null}
                    <CaseAddFilterMenu
                      properties={secretFilterProperties}
                      showLabel={!hasFilterChips}
                    />
                  </fieldset>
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

            <ScrollArea className="flex-1 min-h-0 [&>[data-radix-scroll-area-viewport]]:[scrollbar-width:none] [&>[data-radix-scroll-area-viewport]::-webkit-scrollbar]:hidden [&>[data-radix-scroll-area-viewport]>div]:!block [&>[data-radix-scroll-area-viewport]>div]:!w-full [&>[data-radix-scroll-area-viewport]>div]:!min-w-0 [&>[data-radix-scroll-area-viewport]>div]:!max-w-full [&>[data-orientation=vertical]]:!hidden [&>[data-orientation=horizontal]]:!hidden">
              <div className="w-full pb-10">
                {filteredGroups.map((group) => {
                  const hasSlackChannelBotAuth =
                    group.name === "slack" && slackChannelBotActive
                  const isExpandable =
                    group.secrets.length > 0 || hasSlackChannelBotAuth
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
                        <RowMenuTarget>
                          <div
                            className={cn(
                              "flex items-center gap-2 px-3 py-1.5 transition-colors",
                              PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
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
                                      ] ?? "Secret"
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
                                      ] ?? "Secret"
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
                              {builtinGap && canFinishBuiltinSetup && (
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
                              )}
                              {(builtinGap && canFinishBuiltinSetup) ||
                              group.template ? (
                                <RowMenu>
                                  <RowMenuButton label="Credential group actions" />
                                  <RowMenuContent>
                                    {builtinGap && canFinishBuiltinSetup && (
                                      <RowMenuItem
                                        onSelect={() =>
                                          openSetup(
                                            "tools",
                                            builtinGap.connectionId
                                          )
                                        }
                                      >
                                        Finish setup
                                      </RowMenuItem>
                                    )}
                                    {group.template && (
                                      <RowMenuItem
                                        onSelect={() =>
                                          setActiveTemplate(group.template)
                                        }
                                      >
                                        Configure
                                      </RowMenuItem>
                                    )}
                                  </RowMenuContent>
                                </RowMenu>
                              ) : null}
                            </ItemActions>
                          </div>
                        </RowMenuTarget>

                        {isExpandable ? (
                          <CollapsibleContent>
                            <div className="divide-y divide-border/50">
                              {hasSlackChannelBotAuth && slackUdfAuth ? (
                                <Item
                                  variant="default"
                                  size="sm"
                                  className="w-full flex-nowrap rounded-none border-none px-3 py-1.5 pl-12 pr-4 text-left"
                                >
                                  <ItemMedia className="translate-y-0 self-center">
                                    <SecretIcon
                                      secretName={group.name}
                                      actions={group.template?.actions}
                                      className="size-6 rounded"
                                    />
                                  </ItemMedia>
                                  <ItemContent className="min-w-0 gap-1">
                                    <ItemTitle className="flex w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                                      <span className="truncate font-medium">
                                        default
                                      </span>
                                      <Badge
                                        variant="secondary"
                                        className="text-[10px]"
                                      >
                                        Via channel bot
                                      </Badge>
                                      <Badge
                                        variant="secondary"
                                        className="font-mono text-[10px]"
                                      >
                                        SLACK_BOT_TOKEN
                                      </Badge>
                                    </ItemTitle>
                                    <p className="text-xs leading-relaxed text-muted-foreground">
                                      Default environment set via{" "}
                                      {slackChannelBotAuthLabel(slackUdfAuth)}.
                                      Takes precedence over the default slack
                                      secret.
                                    </p>
                                  </ItemContent>
                                  <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 self-start pl-3">
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      className="h-7 px-2 text-xs text-muted-foreground"
                                      asChild
                                    >
                                      <Link
                                        href={`/workspaces/${workspaceId}/agents/channels`}
                                      >
                                        Manage in Channels
                                        <ArrowUpRight className="ml-1 size-3.5" />
                                      </Link>
                                    </Button>
                                  </ItemActions>
                                </Item>
                              ) : null}
                              {group.secrets.map((secret) => {
                                const provider = providerForSource(
                                  secret.source
                                )
                                const isExternal = provider !== null
                                const renderItem = (
                                  check: SecretReferenceCheck | null
                                ) => (
                                  <RowMenuTarget key={secret.id}>
                                    <Item
                                      variant="default"
                                      size="sm"
                                      className="w-full flex-nowrap rounded-none border-none px-3 py-1.5 pl-12 pr-4 text-left"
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
                                          {hasSlackChannelBotAuth &&
                                          normalizeSecretEnvironment(
                                            secret.environment
                                          ) === "default" ? (
                                            <Badge
                                              variant="outline"
                                              className="text-[10px] text-muted-foreground"
                                            >
                                              Overridden by channel bot
                                            </Badge>
                                          ) : null}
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
                                              secret.remote_reference ??
                                              undefined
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
                                        {(((isExternal
                                          ? externalSecretStoresEnabled
                                          : true) &&
                                          canUpdateSecrets) ||
                                          canDeleteSecrets) && (
                                          <RowMenu>
                                            <RowMenuButton label="Secret actions" />
                                            <RowMenuContent>
                                              {isExternal
                                                ? externalSecretStoresEnabled &&
                                                  canUpdateSecrets && (
                                                    <RowMenuItem
                                                      onClick={(event) => {
                                                        event.stopPropagation()
                                                        setEditingExternalSecret(
                                                          secret
                                                        )
                                                      }}
                                                    >
                                                      Edit
                                                    </RowMenuItem>
                                                  )
                                                : canUpdateSecrets && (
                                                    <EditCredentialsDialogTrigger
                                                      asChild
                                                    >
                                                      <RowMenuItem
                                                        onClick={(event) => {
                                                          event.stopPropagation()
                                                          setSelectedSecret(
                                                            secret
                                                          )
                                                        }}
                                                      >
                                                        Edit
                                                      </RowMenuItem>
                                                    </EditCredentialsDialogTrigger>
                                                  )}
                                              {canDeleteSecrets && (
                                                <DeleteSecretAlertDialogTrigger
                                                  asChild
                                                >
                                                  <RowMenuItem
                                                    disabled={isManaged(
                                                      "secret_metadata",
                                                      secret.id
                                                    )}
                                                    className="text-destructive focus:text-destructive"
                                                    onClick={(event) => {
                                                      event.stopPropagation()
                                                      setSelectedSecret(secret)
                                                    }}
                                                  >
                                                    Delete
                                                  </RowMenuItem>
                                                </DeleteSecretAlertDialogTrigger>
                                              )}
                                            </RowMenuContent>
                                          </RowMenu>
                                        )}
                                      </ItemActions>
                                    </Item>
                                  </RowMenuTarget>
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
            <span>
              {environments.length}{" "}
              {environments.length === 1 ? "environment" : "environments"}
            </span>
          ) : null}
        </div>
      </ItemContent>
    </Item>
  )
}
