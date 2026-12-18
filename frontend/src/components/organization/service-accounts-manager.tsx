"use client"

import { format, formatDistanceToNow } from "date-fns"
import {
  BotIcon,
  ChevronRightIcon,
  CircleCheckIcon,
  CircleDotIcon,
  CircleXIcon,
  ClockIcon,
  KeyRoundIcon,
  PlusIcon,
  RefreshCwIcon,
  SearchIcon,
  ShieldIcon,
  SquarePenIcon,
} from "lucide-react"
import {
  type SetStateAction,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react"
import type {
  ScopeRead,
  ServiceAccountApiKeyCreate,
  ServiceAccountApiKeyIssueResponse,
  ServiceAccountApiKeyRead,
  ServiceAccountCreate,
  ServiceAccountRead,
  ServiceAccountScopeRead,
  ServiceAccountUpdate,
} from "@/client"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { CopyButton } from "@/components/copy-button"
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import { AlertNotification } from "@/components/notifications"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { PermissionsEditor } from "@/components/rbac/permissions-editor"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import type { TracecatApiError } from "@/lib/errors"
import { useQuery } from "@/lib/query"
import { cn } from "@/lib/utils"

interface ServiceAccountApiKeysPage {
  items?: ServiceAccountApiKeyRead[]
  next_cursor?: string | null
}

interface ServiceAccountsManagerProps {
  kindLabel: string
  serviceAccounts: ServiceAccountRead[]
  nextCursor: string | null
  isLoading: boolean
  error: Error | null
  availableScopes: ServiceAccountScopeRead[]
  createPending: boolean
  updatePending: boolean
  disablePending: boolean
  enablePending: boolean
  issueApiKeyPending: boolean
  revokeApiKeyPending: boolean
  apiKeysQueryKeyPrefix: readonly unknown[]
  canCreate?: boolean
  canUpdate?: boolean
  canDisable?: boolean
  openCreateSignal?: string | null
  /** Shows the create button in the toolbar, for pages with no top-bar action. */
  showCreateAction?: boolean
  onCreateSignalConsumed?: () => void
  onCreate: (
    requestBody: ServiceAccountCreate
  ) => Promise<ServiceAccountApiKeyIssueResponse>
  onUpdate: (params: {
    serviceAccountId: string
    requestBody: ServiceAccountUpdate
  }) => Promise<ServiceAccountRead>
  onDisable: (serviceAccountId: string) => Promise<void>
  onEnable: (serviceAccountId: string) => Promise<void>
  onIssueApiKey: (params: {
    serviceAccountId: string
    requestBody: ServiceAccountApiKeyCreate
  }) => Promise<ServiceAccountApiKeyIssueResponse>
  onRevokeApiKey: (params: {
    serviceAccountId: string
    apiKeyId: string
  }) => Promise<void>
  listApiKeys: (serviceAccountId: string) => Promise<ServiceAccountApiKeysPage>
}

interface ServiceAccountDraft {
  name: string
  description: string
  scopeIds: string[]
  initialKeyName: string
}

type ServiceAccountStatusValue = "active" | "disabled" | "no-active-key"

type ActionDialogState =
  | {
      type: "disable"
      serviceAccount: ServiceAccountRead
    }
  | {
      type: "enable"
      serviceAccount: ServiceAccountRead
    }
  | {
      type: "revoke-api-key"
      serviceAccount: ServiceAccountRead
      apiKey: ServiceAccountApiKeyRead
    }

const EMPTY_DRAFT: ServiceAccountDraft = {
  name: "",
  description: "",
  scopeIds: [],
  initialKeyName: "Primary",
}

type ServiceAccountStatusGroup = "active" | "disabled" | "no_active_key"

interface StatusGroupConfig {
  label: string
  dotClassName: string
  textClassName: string
}

const STATUS_GROUPS: Record<ServiceAccountStatusGroup, StatusGroupConfig> = {
  active: {
    label: "Active",
    dotClassName: "bg-green-500",
    textClassName: "text-green-700 dark:text-green-400",
  },
  disabled: {
    label: "Disabled",
    dotClassName: "bg-muted-foreground",
    textClassName: "text-muted-foreground",
  },
  no_active_key: {
    label: "No active key",
    dotClassName: "bg-rose-500",
    textClassName: "text-rose-700 dark:text-rose-400",
  },
}

function getServiceAccountGroup(
  serviceAccount: ServiceAccountRead
): ServiceAccountStatusGroup {
  if (serviceAccount.disabled_at) return "disabled"
  if (!serviceAccount.active_api_key) return "no_active_key"
  return "active"
}

const SERVICE_ACCOUNT_STATUS_OPTIONS: Array<{
  value: ServiceAccountStatusValue
  label: string
}> = [
  { value: "active", label: "Active" },
  { value: "disabled", label: "Disabled" },
  { value: "no-active-key", label: "No active key" },
]

function createDefaultServiceAccountStatusFilter(): MultiFilterState<ServiceAccountStatusValue> {
  return { values: ["active"], mode: "include" }
}

function getServiceAccountStatusValue(
  serviceAccount: ServiceAccountRead
): ServiceAccountStatusValue {
  if (serviceAccount.disabled_at) {
    return "disabled"
  }
  if (!serviceAccount.active_api_key) {
    return "no-active-key"
  }
  return "active"
}

function isServiceAccountStatusValue(
  value: string
): value is ServiceAccountStatusValue {
  return value === "active" || value === "disabled" || value === "no-active-key"
}

const SERVICE_ACCOUNT_NAME_COLUMN_CLASS =
  "min-w-0 w-[220px] shrink-0 truncate text-xs font-medium"
const SERVICE_ACCOUNT_STATUS_COLUMN_CLASS = "w-[120px] shrink-0"
const SERVICE_ACCOUNT_DESCRIPTION_COLUMN_CLASS =
  "min-w-0 flex-1 truncate text-xs text-muted-foreground"
const SERVICE_ACCOUNT_CREATOR_COLUMN_CLASS =
  "w-[260px] shrink-0 truncate text-left text-xs text-muted-foreground"
const SERVICE_ACCOUNT_SUMMARY_COLUMN_CLASS =
  "flex w-[130px] shrink-0 items-center gap-2"
const INLINE_NAME_HIGHLIGHT_CLASS =
  "mx-1 inline-flex rounded bg-secondary px-1.5 py-0.5 align-middle font-mono text-xs font-normal text-foreground"

function formatUserIdLabel(userId: string): string {
  if (userId.length <= 12) {
    return userId
  }
  return `${userId.slice(0, 8)}...${userId.slice(-4)}`
}

function getUserDisplayName(
  user:
    | {
        email: string
        first_name?: string | null
        last_name?: string | null
      }
    | null
    | undefined,
  userId: string | null | undefined
): string | null {
  if (user) {
    return user.email
  }
  if (!userId) {
    return null
  }
  return formatUserIdLabel(userId)
}

function getApiErrorDetail(error: unknown, fallback: string): string {
  if (typeof error === "object" && error !== null) {
    const apiError = error as TracecatApiError
    if (typeof apiError.body?.detail === "string") {
      return apiError.body.detail
    }
  }
  return fallback
}

function formatTimestamp(value?: string | null): string {
  if (!value) {
    return "Never"
  }

  return formatDistanceToNow(new Date(value), { addSuffix: true })
}

function formatFullTimestamp(value?: string | null): string {
  if (!value) {
    return "Never"
  }

  return format(new Date(value), "PPpp")
}

function getApiKeyStatusLabel(apiKey: ServiceAccountApiKeyRead): string {
  return apiKey.revoked_at ? "Revoked" : "Active"
}

function getApiKeyStatusTone(apiKey: ServiceAccountApiKeyRead): {
  dotClassName: string
  textClassName: string
} {
  return apiKey.revoked_at
    ? {
        dotClassName: "bg-rose-500",
        textClassName: "text-rose-700 dark:text-rose-400",
      }
    : {
        dotClassName: "bg-green-500",
        textClassName: "text-green-700 dark:text-green-400",
      }
}

function matchesServiceAccountSearchQuery(
  serviceAccount: ServiceAccountRead,
  searchQuery: string
): boolean {
  const normalizedQuery = searchQuery.trim().toLowerCase()
  if (!normalizedQuery) {
    return true
  }

  const searchableParts = [
    serviceAccount.name,
    serviceAccount.description,
    serviceAccount.active_api_key?.name,
    serviceAccount.active_api_key?.preview,
    ...(serviceAccount.scopes?.map((scope) => scope.name) ?? []),
  ]

  return searchableParts.some((part) =>
    part?.toLowerCase().includes(normalizedQuery)
  )
}

function LastUsedIndicator({ value }: { value?: string | null }) {
  const relativeTimestamp = formatTimestamp(value)
  const fullTimestamp = formatFullTimestamp(value)
  const label = !value ? "Last used: Never" : `Last used ${relativeTimestamp}`
  const accessibleLabel = value ? `${label}; ${fullTimestamp}` : label

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          className={cn(
            "flex size-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors",
            "hover:bg-muted hover:text-foreground focus:outline-none focus:ring-1 focus:ring-inset focus:ring-ring"
          )}
          tabIndex={0}
          aria-label={accessibleLabel}
          onClick={(event) => event.stopPropagation()}
          onKeyDown={(event) => event.stopPropagation()}
        >
          <ClockIcon className="size-3.5" />
        </span>
      </TooltipTrigger>
      <TooltipContent className="text-xs">
        <div className="flex flex-col gap-1">
          <span>{label}</span>
          {value ? (
            <span className="text-muted-foreground">{fullTimestamp}</span>
          ) : null}
        </div>
      </TooltipContent>
    </Tooltip>
  )
}

function sortServiceAccountScopes(
  scopes: ServiceAccountScopeRead[]
): ServiceAccountScopeRead[] {
  return [...scopes].sort((left, right) => left.name.localeCompare(right.name))
}

function ServiceAccountDetailPanel({
  serviceAccount,
  expanded,
  listApiKeys,
  apiKeysQueryKeyPrefix,
  canUpdate,
  revokeApiKeyPending,
  onOpenActionDialog,
}: {
  serviceAccount: ServiceAccountRead
  expanded: boolean
  listApiKeys: (serviceAccountId: string) => Promise<ServiceAccountApiKeysPage>
  apiKeysQueryKeyPrefix: readonly unknown[]
  canUpdate: boolean
  revokeApiKeyPending: boolean
  onOpenActionDialog: (state: ActionDialogState) => void
}) {
  const {
    data: apiKeysPage,
    isLoading,
    error,
  } = useQuery({
    queryKey: [...apiKeysQueryKeyPrefix, serviceAccount.id, "api-keys"],
    queryFn: async () => await listApiKeys(serviceAccount.id),
    enabled: expanded,
  })

  if (!expanded) {
    return null
  }

  return (
    <div className="border-t bg-background px-4 py-4">
      <div className="flex flex-col gap-6">
        <section className="space-y-3">
          <div className="inline-flex items-center gap-2 text-sm font-medium">
            <ShieldIcon className="size-3.5 text-muted-foreground" />
            <span>Scopes</span>
          </div>
          {(serviceAccount.scopes?.length ?? 0) > 0 ? (
            <div className="flex flex-wrap gap-2">
              {sortServiceAccountScopes(serviceAccount.scopes ?? []).map(
                (scope) => (
                  <Badge
                    key={scope.id}
                    variant="secondary"
                    className="px-2 py-0.5 font-mono text-[10px] font-normal text-muted-foreground"
                  >
                    {scope.name}
                  </Badge>
                )
              )}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">No scopes assigned.</p>
          )}
        </section>

        <section className="space-y-3">
          <div className="inline-flex items-center gap-2 text-sm font-medium">
            <KeyRoundIcon className="size-3.5 text-muted-foreground" />
            <span>API keys</span>
          </div>
          {error ? (
            <AlertNotification
              level="error"
              message={`Error loading API keys: ${error.message}`}
            />
          ) : isLoading ? (
            <div className="text-xs text-muted-foreground">
              Loading API keys...
            </div>
          ) : (apiKeysPage?.items?.length ?? 0) === 0 ? (
            <Empty className="border-0 px-0">
              <EmptyHeader>
                <EmptyMedia variant="icon">
                  <KeyRoundIcon />
                </EmptyMedia>
                <EmptyTitle>No API keys</EmptyTitle>
                <EmptyDescription>
                  This service account does not have any issued keys yet.
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          ) : (
            <div className="bg-background">
              <Table>
                <TableHeader>
                  <TableRow className="hover:bg-transparent">
                    <TableHead className="text-xs">Name</TableHead>
                    <TableHead className="text-xs">Status</TableHead>
                    <TableHead className="text-xs">Secret key</TableHead>
                    <TableHead className="text-xs">Created by</TableHead>
                    <TableHead className="text-xs">Created</TableHead>
                    <TableHead className="text-xs">Last used</TableHead>
                    <TableHead className="h-8 w-[40px]" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {apiKeysPage?.items?.map((apiKey) => {
                    const statusTone = getApiKeyStatusTone(apiKey)

                    return (
                      <RowMenuTarget key={apiKey.id}>
                        <TableRow className="hover:bg-transparent">
                          <TableCell>
                            <span className="truncate text-xs font-medium">
                              {apiKey.name}
                            </span>
                          </TableCell>
                          <TableCell>
                            <Badge
                              variant="secondary"
                              className={cn(
                                "h-5 gap-1.5 bg-secondary px-2 text-[10px] font-normal",
                                statusTone.textClassName
                              )}
                            >
                              <span
                                className={cn(
                                  "size-1.5 rounded-full",
                                  statusTone.dotClassName
                                )}
                              />
                              {getApiKeyStatusLabel(apiKey)}
                            </Badge>
                          </TableCell>
                          <TableCell className="font-mono text-xs text-muted-foreground">
                            {apiKey.preview}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {getUserDisplayName(
                              apiKey.created_by_user,
                              apiKey.created_by
                            ) ?? "Unknown"}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {formatTimestamp(apiKey.created_at)}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {formatTimestamp(apiKey.last_used_at)}
                          </TableCell>
                          <TableCell className="text-right">
                            <div className="flex items-center justify-end gap-1">
                              <RowMenu>
                                <RowMenuButton label="API key actions" />
                                <RowMenuContent>
                                  <RowMenuItem
                                    disabled={
                                      revokeApiKeyPending ||
                                      Boolean(apiKey.revoked_at) ||
                                      !canUpdate
                                    }
                                    onClick={() =>
                                      onOpenActionDialog({
                                        type: "revoke-api-key",
                                        serviceAccount,
                                        apiKey,
                                      })
                                    }
                                    className="gap-2"
                                  >
                                    <CircleXIcon className="size-3.5 text-destructive" />
                                    Revoke API key
                                  </RowMenuItem>
                                </RowMenuContent>
                              </RowMenu>
                            </div>
                          </TableCell>
                        </TableRow>
                      </RowMenuTarget>
                    )
                  })}
                </TableBody>
              </Table>
            </div>
          )}

          {apiKeysPage?.next_cursor ? (
            <p className="mt-4 text-xs text-muted-foreground">
              Only the first page of API keys is shown in this view.
            </p>
          ) : null}
        </section>
      </div>
    </div>
  )
}

export function ServiceAccountsManager({
  kindLabel,
  serviceAccounts,
  nextCursor,
  isLoading,
  error,
  availableScopes,
  createPending,
  updatePending,
  disablePending,
  enablePending,
  issueApiKeyPending,
  revokeApiKeyPending,
  apiKeysQueryKeyPrefix,
  canCreate = true,
  canUpdate = true,
  canDisable = true,
  openCreateSignal,
  showCreateAction = false,
  onCreateSignalConsumed,
  onCreate,
  onUpdate,
  onDisable,
  onEnable,
  onIssueApiKey,
  onRevokeApiKey,
  listApiKeys,
}: ServiceAccountsManagerProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingServiceAccount, setEditingServiceAccount] =
    useState<ServiceAccountRead | null>(null)
  const [actionDialogState, setActionDialogState] =
    useState<ActionDialogState | null>(null)
  const [issueTarget, setIssueTarget] = useState<ServiceAccountRead | null>(
    null
  )
  const [issueKeyName, setIssueKeyName] = useState("Primary")
  const [draft, setDraft] = useState<ServiceAccountDraft>(EMPTY_DRAFT)
  const [issuedCredential, setIssuedCredential] =
    useState<ServiceAccountApiKeyIssueResponse | null>(null)
  const [searchQuery, setSearchQuery] = useState("")
  const [statusFilter, setStatusFilter] = useState<
    MultiFilterState<ServiceAccountStatusValue>
  >(createDefaultServiceAccountStatusFilter)
  const [expandedServiceAccountId, setExpandedServiceAccountId] = useState<
    string | null
  >(null)

  useEffect(() => {
    if (!dialogOpen) {
      setEditingServiceAccount(null)
      setDraft(EMPTY_DRAFT)
    }
  }, [dialogOpen])

  useEffect(() => {
    if (!openCreateSignal || !canCreate) {
      return
    }
    openCreateDialog()
    onCreateSignalConsumed?.()
  }, [canCreate, onCreateSignalConsumed, openCreateSignal])

  const permissionScopes = useMemo<ScopeRead[]>(
    () =>
      availableScopes.map((scope) => ({
        ...scope,
        source: "platform",
        source_ref: null,
        organization_id: null,
        created_at: "",
        updated_at: "",
      })),
    [availableScopes]
  )

  const selectedScopeIds = useMemo(
    () => new Set(draft.scopeIds),
    [draft.scopeIds]
  )

  const setSelectedScopeIds = useCallback(
    (update: SetStateAction<Set<string>>) => {
      setDraft((current) => {
        const next =
          typeof update === "function"
            ? update(new Set(current.scopeIds))
            : update
        return { ...current, scopeIds: Array.from(next) }
      })
    },
    []
  )

  const isSaving = createPending || updatePending
  const isActionPending =
    disablePending || enablePending || revokeApiKeyPending || issueApiKeyPending
  const filteredServiceAccounts = useMemo(
    () =>
      serviceAccounts.filter(
        (serviceAccount) =>
          matchesMultiFilter(
            getServiceAccountStatusValue(serviceAccount),
            statusFilter
          ) && matchesServiceAccountSearchQuery(serviceAccount, searchQuery)
      ),
    [searchQuery, serviceAccounts, statusFilter]
  )

  const hasActiveFilters =
    searchQuery.trim().length > 0 || isMultiFilterActive(statusFilter)

  const statusFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <CircleDotIcon className="size-3.5 text-muted-foreground" />,
      options: SERVICE_ACCOUNT_STATUS_OPTIONS,
      value: statusFilter.values,
      onChange: (values) =>
        setStatusFilter((prev) => ({
          ...prev,
          values: values.filter(isServiceAccountStatusValue),
        })),
    },
  ]

  const openCreateDialog = () => {
    setEditingServiceAccount(null)
    setDraft(EMPTY_DRAFT)
    setDialogOpen(true)
  }

  const openEditDialog = (serviceAccount: ServiceAccountRead) => {
    setEditingServiceAccount(serviceAccount)
    setDraft({
      name: serviceAccount.name,
      description: serviceAccount.description ?? "",
      scopeIds: serviceAccount.scopes?.map((scope) => scope.id) ?? [],
      initialKeyName: serviceAccount.active_api_key?.name ?? "Primary",
    })
    setDialogOpen(true)
  }

  async function handleSave() {
    const trimmedName = draft.name.trim()
    if (!trimmedName) {
      toast({
        title: "Name required",
        description: "Service accounts must have a name.",
        variant: "warning",
      })
      return
    }

    try {
      if (editingServiceAccount) {
        await onUpdate({
          serviceAccountId: editingServiceAccount.id,
          requestBody: {
            name: trimmedName,
            description: draft.description.trim() || null,
            scope_ids: draft.scopeIds,
          },
        })
        toast({
          title: `${kindLabel} service account updated`,
          description: `${trimmedName} was updated.`,
        })
      } else {
        const response = await onCreate({
          name: trimmedName,
          description: draft.description.trim() || null,
          scope_ids: draft.scopeIds,
          initial_key_name: draft.initialKeyName.trim() || "Primary",
        })
        setIssuedCredential(response)
        toast({
          title: `${kindLabel} service account created`,
          description:
            "Copy the initial API key now. It will not be shown again.",
        })
      }
      setDialogOpen(false)
    } catch (saveError) {
      toast({
        title: `Failed to save ${kindLabel.toLowerCase()} service account`,
        description: getApiErrorDetail(saveError, "Please try again."),
        variant: "destructive",
      })
    }
  }

  async function handleConfirmAction() {
    if (!actionDialogState) {
      return
    }

    try {
      if (actionDialogState.type === "disable") {
        await onDisable(actionDialogState.serviceAccount.id)
        toast({
          title: "Service account disabled",
          description: `${actionDialogState.serviceAccount.name} can no longer authenticate.`,
        })
      } else if (actionDialogState.type === "enable") {
        await onEnable(actionDialogState.serviceAccount.id)
        toast({
          title: "Service account enabled",
          description: `${actionDialogState.serviceAccount.name} can authenticate again.`,
        })
      } else {
        await onRevokeApiKey({
          serviceAccountId: actionDialogState.serviceAccount.id,
          apiKeyId: actionDialogState.apiKey.id,
        })
        toast({
          title: "API key revoked",
          description: `${actionDialogState.apiKey.name} was revoked.`,
        })
      }
      setActionDialogState(null)
    } catch (actionError) {
      toast({
        title: "Action failed",
        description: getApiErrorDetail(actionError, "Please try again."),
        variant: "destructive",
      })
    }
  }

  async function handleIssueApiKey() {
    if (!issueTarget) {
      return
    }

    try {
      const response = await onIssueApiKey({
        serviceAccountId: issueTarget.id,
        requestBody: {
          name: issueKeyName.trim() || "Primary",
        },
      })
      setIssuedCredential(response)
      setIssueTarget(null)
      setIssueKeyName("Primary")
      toast({
        title: "API key issued",
        description:
          "Copy the replacement API key now. It will not be shown again.",
      })
    } catch (issueError) {
      toast({
        title: "Failed to issue API key",
        description: getApiErrorDetail(issueError, "Please try again."),
        variant: "destructive",
      })
    }
  }

  if (error) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading ${kindLabel.toLowerCase()} service accounts: ${error.message}`}
      />
    )
  }

  return (
    <div className="flex size-full flex-col">
      {canCreate && showCreateAction ? (
        <HeaderActionsPortal>
          <Button
            variant="outline"
            size="sm"
            className="h-7 bg-background text-xs"
            onClick={openCreateDialog}
          >
            <PlusIcon className="mr-1 size-3.5" />
            Create service account
          </Button>
        </HeaderActionsPortal>
      ) : null}
      <div className="shrink-0">
        <PageToolbar
          actions={
            <span className="text-xs text-muted-foreground">
              {filteredServiceAccounts.length}{" "}
              {filteredServiceAccounts.length === 1
                ? "service account"
                : "service accounts"}
            </span>
          }
        >
          <ListHeaderSearch
            placeholder="Search service accounts..."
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
                  setStatusFilter(createEmptyMultiFilter())
                }}
              />
            ) : undefined
          }
        >
          <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <legend className="sr-only">Service account filters</legend>
            {isMultiFilterActive(statusFilter) ? (
              <CaseMultiFilterChip
                label="Status"
                noun="status"
                icon={
                  <CircleDotIcon className="size-3.5 text-muted-foreground" />
                }
                options={SERVICE_ACCOUNT_STATUS_OPTIONS}
                value={statusFilter.values}
                onChange={(values) =>
                  setStatusFilter((prev) => ({
                    ...prev,
                    values: values.filter(isServiceAccountStatusValue),
                  }))
                }
                mode={statusFilter.mode}
                onModeChange={(mode) =>
                  setStatusFilter((prev) => ({ ...prev, mode }))
                }
              />
            ) : null}
            <CaseAddFilterMenu
              properties={statusFilterProperties}
              showLabel={!isMultiFilterActive(statusFilter)}
            />
          </fieldset>
        </PageFilterBar>
        <div className="flex h-9 items-center gap-3 border-b px-3 text-xs font-medium text-muted-foreground">
          <div className="w-7 shrink-0" />
          <div className="flex min-w-0 flex-1 items-center gap-3">
            <span className="w-[244px] shrink-0">Name</span>
            <span className={SERVICE_ACCOUNT_STATUS_COLUMN_CLASS}>Status</span>
            <span className="min-w-0 flex-1">Description</span>
            <span className="w-[260px] shrink-0">Created by</span>
            <span className="w-[130px] shrink-0">Access</span>
          </div>
          <div className="w-[92px] shrink-0" />
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <div className="px-4 py-3 text-sm text-muted-foreground">
            Loading service accounts...
          </div>
        ) : serviceAccounts.length === 0 ? (
          <Empty className="h-full rounded-none border-0">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <KeyRoundIcon />
              </EmptyMedia>
              <EmptyTitle>No service accounts</EmptyTitle>
              <EmptyDescription>
                Create a service account to manage machine access for this{" "}
                {kindLabel.toLowerCase()}.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : filteredServiceAccounts.length === 0 ? (
          <Empty className="h-full rounded-none border-0">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <SearchIcon />
              </EmptyMedia>
              <EmptyTitle>No matching service accounts</EmptyTitle>
              <EmptyDescription>
                Adjust the search query or filters to find a service account.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div className="divide-y divide-border/50">
            {filteredServiceAccounts.map((serviceAccount) => {
              const isExpanded = expandedServiceAccountId === serviceAccount.id
              const statusGroup = getServiceAccountGroup(serviceAccount)
              const statusConfig = STATUS_GROUPS[statusGroup]
              const ownerLabel = getUserDisplayName(
                serviceAccount.owner_user,
                serviceAccount.owner_user_id
              )

              return (
                <div key={serviceAccount.id}>
                  <RowMenuTarget>
                    <div
                      className={cn(
                        "group/item flex cursor-pointer items-center gap-3 px-3 py-2 text-left transition-colors",
                        "hover:bg-muted/50",
                        isExpanded && "bg-muted/30"
                      )}
                      role="button"
                      tabIndex={0}
                      onClick={() =>
                        setExpandedServiceAccountId(
                          isExpanded ? null : serviceAccount.id
                        )
                      }
                      onKeyDown={(event) => {
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault()
                          setExpandedServiceAccountId(
                            isExpanded ? null : serviceAccount.id
                          )
                        }
                      }}
                      aria-expanded={isExpanded}
                    >
                      <div className="flex h-7 w-7 shrink-0 items-center justify-center">
                        <ChevronRightIcon
                          className={cn(
                            "size-4 text-muted-foreground transition-transform duration-200",
                            isExpanded && "rotate-90"
                          )}
                        />
                      </div>

                      <div className="flex min-w-0 flex-1 items-center gap-3 overflow-hidden">
                        <div className="flex min-w-0 shrink-0 items-center gap-2">
                          <BotIcon className="size-4 shrink-0 text-muted-foreground" />
                          <span className={SERVICE_ACCOUNT_NAME_COLUMN_CLASS}>
                            {serviceAccount.name}
                          </span>
                        </div>

                        <div className={SERVICE_ACCOUNT_STATUS_COLUMN_CLASS}>
                          <Badge
                            variant="secondary"
                            className={cn(
                              "h-5 shrink-0 gap-1.5 bg-secondary px-1.5 py-0 text-[10px] font-normal",
                              statusConfig.textClassName
                            )}
                          >
                            <span
                              className={cn(
                                "size-1.5 shrink-0 rounded-full",
                                statusConfig.dotClassName
                              )}
                            />
                            <span>{statusConfig.label}</span>
                          </Badge>
                        </div>

                        <span
                          className={SERVICE_ACCOUNT_DESCRIPTION_COLUMN_CLASS}
                        >
                          {serviceAccount.description ?? ""}
                        </span>

                        <span
                          className={SERVICE_ACCOUNT_CREATOR_COLUMN_CLASS}
                          title={ownerLabel ?? undefined}
                        >
                          {ownerLabel ? `Created by ${ownerLabel}` : ""}
                        </span>

                        <div className={SERVICE_ACCOUNT_SUMMARY_COLUMN_CLASS}>
                          <Badge
                            variant="secondary"
                            className="h-5 shrink-0 gap-1 px-1.5 py-0 text-[10px] font-normal"
                          >
                            <ShieldIcon className="size-3 shrink-0 text-muted-foreground" />
                            {(serviceAccount.scopes?.length ?? 0).toString()}
                          </Badge>
                          <Badge
                            variant="secondary"
                            className="h-5 shrink-0 gap-1 px-1.5 py-0 text-[10px] font-normal"
                          >
                            <KeyRoundIcon className="size-3 shrink-0 text-muted-foreground" />
                            {(
                              serviceAccount.api_key_counts?.total ?? 0
                            ).toString()}
                          </Badge>
                          <LastUsedIndicator
                            value={serviceAccount.last_used_at}
                          />
                        </div>
                      </div>

                      <div
                        className="flex shrink-0 items-center gap-1 opacity-0 transition-opacity focus-within:opacity-100 group-hover/item:opacity-100"
                        onClick={(event) => event.stopPropagation()}
                        onKeyDown={(event) => event.stopPropagation()}
                      >
                        <RowMenu>
                          <RowMenuButton />
                          <RowMenuContent>
                            <RowMenuItem
                              disabled={!canUpdate}
                              onClick={() => openEditDialog(serviceAccount)}
                              className="gap-2"
                            >
                              <SquarePenIcon className="size-3.5" />
                              Edit service account
                            </RowMenuItem>
                            <RowMenuItem
                              disabled={
                                Boolean(serviceAccount.disabled_at) ||
                                !canUpdate
                              }
                              onClick={() => {
                                setIssueTarget(serviceAccount)
                                setIssueKeyName(
                                  serviceAccount.active_api_key?.name ??
                                    "Primary"
                                )
                              }}
                              className="gap-2"
                            >
                              <RefreshCwIcon className="size-3.5" />
                              Create API key
                            </RowMenuItem>
                            <RowMenuItem
                              disabled={!canDisable}
                              onClick={() =>
                                setActionDialogState({
                                  type: serviceAccount.disabled_at
                                    ? "enable"
                                    : "disable",
                                  serviceAccount,
                                })
                              }
                              className="gap-2"
                            >
                              {serviceAccount.disabled_at ? (
                                <CircleCheckIcon className="size-3.5 text-green-600" />
                              ) : (
                                <CircleXIcon className="size-3.5 text-destructive" />
                              )}
                              {serviceAccount.disabled_at
                                ? "Enable service account"
                                : "Disable service account"}
                            </RowMenuItem>
                          </RowMenuContent>
                        </RowMenu>
                      </div>
                    </div>
                  </RowMenuTarget>
                  {isExpanded && (
                    <ServiceAccountDetailPanel
                      serviceAccount={serviceAccount}
                      expanded={isExpanded}
                      listApiKeys={listApiKeys}
                      apiKeysQueryKeyPrefix={apiKeysQueryKeyPrefix}
                      canUpdate={canUpdate}
                      revokeApiKeyPending={revokeApiKeyPending}
                      onOpenActionDialog={setActionDialogState}
                    />
                  )}
                </div>
              )
            })}
          </div>
        )}

        {nextCursor ? (
          <div className="flex h-10 items-center justify-center text-xs text-muted-foreground">
            Only the first page of service accounts is shown.
          </div>
        ) : null}
      </div>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent size="xl" className="max-w-4xl">
          <form
            onSubmit={async (event) => {
              event.preventDefault()
              await handleSave()
            }}
            className="flex min-h-0 flex-1 flex-col"
          >
            <DialogHeader>
              <DialogTitle>
                {editingServiceAccount
                  ? "Edit service account"
                  : "Create service account"}
              </DialogTitle>
              <DialogDescription>
                {editingServiceAccount
                  ? "Update the service account name, description, and permissions."
                  : `Create a ${kindLabel.toLowerCase()} service account with specific permissions.`}
              </DialogDescription>
            </DialogHeader>
            <DialogBody className="gap-5">
              <div className="flex flex-col gap-5">
                <div
                  className={cn(
                    "grid gap-3",
                    editingServiceAccount ? "sm:grid-cols-2" : "sm:grid-cols-3"
                  )}
                >
                  <div className="space-y-1.5">
                    <Label htmlFor="service-account-name">
                      Service account name
                    </Label>
                    <Input
                      id="service-account-name"
                      name="service-account-name"
                      value={draft.name}
                      onChange={(event) =>
                        setDraft((current) => ({
                          ...current,
                          name: event.target.value,
                        }))
                      }
                      placeholder="e.g., CI deployer"
                      required
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="service-account-description">
                      Description
                    </Label>
                    <Input
                      id="service-account-description"
                      name="service-account-description"
                      value={draft.description}
                      onChange={(event) =>
                        setDraft((current) => ({
                          ...current,
                          description: event.target.value,
                        }))
                      }
                      placeholder="Optional description"
                    />
                  </div>
                  {!editingServiceAccount ? (
                    <div className="space-y-1.5">
                      <Label htmlFor="service-account-initial-key-name">
                        First API key label
                      </Label>
                      <Input
                        id="service-account-initial-key-name"
                        name="service-account-initial-key-name"
                        value={draft.initialKeyName}
                        onChange={(event) =>
                          setDraft((current) => ({
                            ...current,
                            initialKeyName: event.target.value,
                          }))
                        }
                        placeholder="Primary"
                      />
                    </div>
                  ) : null}
                </div>

                <PermissionsEditor
                  scopes={permissionScopes}
                  selectedScopeIds={selectedScopeIds}
                  onSelectedScopeIdsChange={setSelectedScopeIds}
                />
              </div>
            </DialogBody>
            <DialogFooter>
              <Button
                size="sm"
                type="submit"
                disabled={
                  isSaving ||
                  (!editingServiceAccount && !canCreate) ||
                  (editingServiceAccount !== null && !canUpdate)
                }
              >
                {isSaving
                  ? "Saving..."
                  : editingServiceAccount
                    ? "Save changes"
                    : "Create service account"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <Dialog
        open={Boolean(issuedCredential)}
        onOpenChange={(open) => {
          if (!open) {
            setIssuedCredential(null)
          }
        }}
      >
        <DialogContent size="sm" className="max-w-md">
          <DialogHeader>
            <DialogTitle>Copy API key</DialogTitle>
            <DialogDescription>
              This secret is only shown once. Copy it now before closing this
              dialog.
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            {issuedCredential ? (
              <div className="flex min-w-0 max-w-full items-center gap-3 rounded-lg bg-muted/60 px-4 py-3.5">
                <code className="min-w-0 flex-1 truncate font-mono text-sm text-foreground/90 select-all">
                  {issuedCredential.issued_api_key.raw_key}
                </code>
                <CopyButton
                  value={issuedCredential.issued_api_key.raw_key}
                  toastMessage="API key copied"
                  tooltipMessage="Copy raw key"
                  className="size-6 shrink-0"
                  iconClassName="size-4 text-foreground/70"
                />
              </div>
            ) : null}
          </DialogBody>
        </DialogContent>
      </Dialog>

      <Dialog
        open={Boolean(issueTarget)}
        onOpenChange={(open) => !open && setIssueTarget(null)}
      >
        <DialogContent size="sm">
          <DialogHeader>
            <DialogTitle>Create API key</DialogTitle>
            <DialogDescription>
              {issueTarget?.active_api_key?.name ? (
                <>
                  The current active key{" "}
                  <span className={INLINE_NAME_HIGHLIGHT_CLASS}>
                    {issueTarget.active_api_key.name}
                  </span>
                  will be revoked and replaced with a new one.
                </>
              ) : (
                "The current active key will be revoked and replaced with a new one."
              )}
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-2">
              <Label htmlFor="issued-key-name">New key label</Label>
              <Input
                id="issued-key-name"
                name="issued-key-name"
                value={issueKeyName}
                onChange={(event) => setIssueKeyName(event.target.value)}
                placeholder="Primary"
              />
            </div>
          </DialogBody>
          <DialogFooter>
            <Button
              size="sm"
              onClick={handleIssueApiKey}
              disabled={issueApiKeyPending}
            >
              {issueApiKeyPending ? "Issuing..." : "Issue key"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={Boolean(actionDialogState)}
        onOpenChange={(open) => {
          if (!open) {
            setActionDialogState(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {actionDialogState?.type === "disable"
                ? "Disable service account"
                : actionDialogState?.type === "enable"
                  ? "Enable service account"
                  : "Revoke API key"}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {actionDialogState?.type === "disable" ? (
                <>
                  <span className={INLINE_NAME_HIGHLIGHT_CLASS}>
                    {actionDialogState.serviceAccount.name}
                  </span>
                  will stop authenticating immediately.
                </>
              ) : actionDialogState?.type === "enable" ? (
                <>
                  <span className={INLINE_NAME_HIGHLIGHT_CLASS}>
                    {actionDialogState.serviceAccount.name}
                  </span>
                  will be able to authenticate again.
                </>
              ) : (
                <>
                  <span className={INLINE_NAME_HIGHLIGHT_CLASS}>
                    {actionDialogState?.apiKey.name}
                  </span>
                  will no longer authenticate.
                </>
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isActionPending}>
              Cancel
            </AlertDialogCancel>
            <AlertDialogAction
              variant={
                actionDialogState?.type === "enable" ? "default" : "destructive"
              }
              disabled={isActionPending}
              onClick={async (event) => {
                event.preventDefault()
                await handleConfirmAction()
              }}
            >
              {isActionPending ? "Working..." : "Confirm"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
