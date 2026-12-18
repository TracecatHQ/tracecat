"use client"

import { format, formatDistanceToNow } from "date-fns"
import {
  ChevronRightIcon,
  CircleDotIcon,
  CircleXIcon,
  GlobeIcon,
  KeyRoundIcon,
  PlugIcon,
  SearchIcon,
  TerminalIcon,
  UserIcon,
} from "lucide-react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback, useEffect, useMemo, useState } from "react"
import type {
  MCPAccessStatus,
  MCPAccessUserRead,
  MCPClientConnectionRead,
  MCPCredentialType,
  MCPPersonalAccessTokenCreate,
  MCPPersonalAccessTokenIssueResponse,
  MCPPersonalAccessTokenRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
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
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { AlertNotification } from "@/components/notifications"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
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
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { toast } from "@/components/ui/use-toast"
import { useAuth } from "@/hooks/use-auth"
import { useWorkspaceMcpAccess } from "@/hooks/use-mcp-access"
import { getApiErrorDetail } from "@/lib/errors"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

type ExpirationPreset = "never" | "7d" | "30d" | "90d" | "custom"
type TokenStatus = "active" | "expired" | "revoked"

const CREATE_MCP_TOKEN_PARAM = "createMcpToken"

const STATUS_OPTIONS: { value: MCPAccessStatus; label: string }[] = [
  { value: "active", label: "Active" },
  { value: "inactive", label: "Inactive" },
]

const CREDENTIAL_OPTIONS: { value: MCPCredentialType; label: string }[] = [
  { value: "mcp_token", label: "API tokens" },
  { value: "oauth_client", label: "OAuth" },
]

function createDefaultStatusFilter(): MultiFilterState<MCPAccessStatus> {
  return { values: ["active"], mode: "include" }
}

function isAccessStatus(value: string): value is MCPAccessStatus {
  return value === "active" || value === "inactive"
}

function isCredentialType(value: string): value is MCPCredentialType {
  return value === "mcp_token" || value === "oauth_client"
}

function getUserCredentialTypes(user: MCPAccessUserRead): MCPCredentialType[] {
  const types: MCPCredentialType[] = []
  if ((user.tokens?.length ?? 0) > 0) {
    types.push("mcp_token")
  }
  if ((user.connections?.length ?? 0) > 0) {
    types.push("oauth_client")
  }
  return types
}

const EXPIRATION_PRESETS: { value: ExpirationPreset; label: string }[] = [
  { value: "never", label: "Never" },
  { value: "7d", label: "7 days" },
  { value: "30d", label: "30 days" },
  { value: "90d", label: "90 days" },
  { value: "custom", label: "Custom" },
]

function addDaysIso(days: number): string {
  const date = new Date()
  date.setDate(date.getDate() + days)
  return date.toISOString()
}

function getPresetExpiresAt(preset: ExpirationPreset): string | null {
  switch (preset) {
    case "never":
      return null
    case "7d":
      return addDaysIso(7)
    case "30d":
      return addDaysIso(30)
    case "90d":
      return addDaysIso(90)
    case "custom":
      return null
  }
}

function getDefaultCustomExpiration(): string {
  const date = new Date()
  date.setDate(date.getDate() + 30)
  const offsetMs = date.getTimezoneOffset() * 60 * 1000
  return new Date(date.getTime() - offsetMs).toISOString().slice(0, 16)
}

function formatRelativeTimestamp(value?: string | null): string {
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

function getTokenStatus(token: MCPPersonalAccessTokenRead): TokenStatus {
  if (token.revoked_at) {
    return "revoked"
  }
  if (token.expires_at && new Date(token.expires_at).getTime() <= Date.now()) {
    return "expired"
  }
  return "active"
}

function getStatusConfig(status: TokenStatus | "inactive"): {
  label: string
  dotClassName: string
  textClassName: string
} {
  switch (status) {
    case "active":
      return {
        label: "Active",
        dotClassName: "bg-green-500",
        textClassName: "text-green-700 dark:text-green-400",
      }
    case "expired":
      return {
        label: "Expired",
        dotClassName: "bg-muted-foreground",
        textClassName: "text-muted-foreground",
      }
    case "inactive":
      return {
        label: "Inactive",
        dotClassName: "bg-muted-foreground",
        textClassName: "text-muted-foreground",
      }
    case "revoked":
      return {
        label: "Revoked",
        dotClassName: "bg-muted-foreground",
        textClassName: "text-muted-foreground",
      }
  }
}

function userMatchesSearch(user: MCPAccessUserRead, query: string): boolean {
  const normalizedQuery = query.trim().toLowerCase()
  if (!normalizedQuery) {
    return true
  }
  const values: (string | null | undefined)[] = [user.email]
  for (const token of user.tokens ?? []) {
    values.push(token.name, token.preview, token.key_id)
  }
  for (const connection of user.connections ?? []) {
    values.push(connection.client_name, connection.ip_address)
  }
  return values.some((value) => value?.toLowerCase().includes(normalizedQuery))
}

function CreateTokenDialog({
  open,
  pending,
  onOpenChange,
  onCreate,
}: {
  open: boolean
  pending: boolean
  onOpenChange: (open: boolean) => void
  onCreate: (requestBody: MCPPersonalAccessTokenCreate) => Promise<void>
}) {
  const [name, setName] = useState("Claude Code")
  const [expirationPreset, setExpirationPreset] =
    useState<ExpirationPreset>("30d")
  const [customExpiration, setCustomExpiration] = useState(
    getDefaultCustomExpiration()
  )

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedName = name.trim()
    if (!trimmedName) {
      toast({
        title: "Name required",
        description: "MCP tokens must have a name.",
        variant: "warning",
      })
      return
    }

    let expiresAt = getPresetExpiresAt(expirationPreset)
    if (expirationPreset === "custom") {
      if (!customExpiration) {
        toast({
          title: "Expiration required",
          description: "Choose a custom expiration time or use another preset.",
          variant: "warning",
        })
        return
      }
      expiresAt = new Date(customExpiration).toISOString()
    }

    await onCreate({
      name: trimmedName,
      expires_at: expiresAt,
    })
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
          <DialogHeader>
            <DialogTitle>Create MCP token</DialogTitle>
            <DialogDescription>
              Create a workspace-scoped bearer secret for MCP clients that
              cannot use OIDC.
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-4">
              <div className="space-y-2">
                <Label htmlFor="mcp-token-name">Name</Label>
                <Input
                  id="mcp-token-name"
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  placeholder="Claude Code"
                />
              </div>

              <div className="space-y-2">
                <Label>Expiration</Label>
                <Select
                  value={expirationPreset}
                  onValueChange={(value) =>
                    setExpirationPreset(value as ExpirationPreset)
                  }
                >
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {EXPIRATION_PRESETS.map((preset) => (
                      <SelectItem key={preset.value} value={preset.value}>
                        {preset.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              {expirationPreset === "custom" ? (
                <div className="space-y-2">
                  <Label htmlFor="mcp-token-custom-expiration">
                    Custom expiration
                  </Label>
                  <Input
                    id="mcp-token-custom-expiration"
                    type="datetime-local"
                    value={customExpiration}
                    onChange={(event) =>
                      setCustomExpiration(event.target.value)
                    }
                  />
                </div>
              ) : null}
            </div>
          </DialogBody>
          <DialogFooter>
            <Button size="sm" type="submit" disabled={pending}>
              {pending ? "Creating..." : "Create token"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function IssuedTokenDialog({
  issuedCredential,
  onClose,
}: {
  issuedCredential: MCPPersonalAccessTokenIssueResponse | null
  onClose: () => void
}) {
  const rawToken = issuedCredential?.issued_token.raw_token ?? ""

  return (
    <Dialog
      open={issuedCredential !== null}
      onOpenChange={(open) => !open && onClose()}
    >
      <DialogContent size="sm" className="w-[calc(100vw-2rem)] max-w-2xl">
        <DialogHeader>
          <DialogTitle>MCP personal access token</DialogTitle>
          <DialogDescription>
            Copy your token now, it will not be shown again. See the{" "}
            <a
              href="https://docs.tracecat.com/automations/tracecat-mcp"
              target="_blank"
              rel="noreferrer"
              className="underline underline-offset-2"
            >
              MCP docs
            </a>{" "}
            on connecting your client.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="flex min-w-0 max-w-full items-center gap-3 rounded-lg bg-muted/60 px-4 py-3.5">
            <code className="min-w-0 flex-1 truncate font-mono text-sm text-foreground/90 select-all">
              {rawToken}
            </code>
            <CopyButton
              value={rawToken}
              toastMessage="MCP token copied."
              tooltipMessage="Copy token"
              className="size-6 shrink-0"
              iconClassName="size-4 text-foreground/70"
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button size="sm" type="button" onClick={onClose}>
            Done
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function StatusBadge({ status }: { status: TokenStatus | "inactive" }) {
  const config = getStatusConfig(status)

  return (
    <Badge
      variant="secondary"
      className={cn(
        "h-5 shrink-0 gap-1.5 bg-secondary px-1.5 py-0 text-[10px] font-normal",
        config.textClassName
      )}
    >
      <span
        className={cn("size-1.5 shrink-0 rounded-full", config.dotClassName)}
      />
      <span>{config.label}</span>
    </Badge>
  )
}

function CountBadge({
  label,
  count,
  children,
}: {
  label: string
  count: number
  children: React.ReactNode
}) {
  return (
    <Badge
      variant="secondary"
      title={`${count} ${label}`}
      className="h-5 shrink-0 gap-1 px-1.5 py-0 text-[10px] font-normal"
    >
      {children}
      {count.toString()}
    </Badge>
  )
}

function Timestamp({ value }: { value?: string | null }) {
  return (
    <span title={formatFullTimestamp(value)}>
      {formatRelativeTimestamp(value)}
    </span>
  )
}

function DetailSection({
  icon,
  title,
  emptyMessage,
  isEmpty,
  children,
}: {
  icon: React.ReactNode
  title: string
  emptyMessage: string
  isEmpty: boolean
  children: React.ReactNode
}) {
  return (
    <section className="space-y-3">
      <div className="inline-flex items-center gap-2 text-sm font-medium">
        {icon}
        <span>{title}</span>
      </div>
      {isEmpty ? (
        <ListEmptyState
          title={emptyMessage.replace(/\.$/, "")}
          description="Try a different search or clear your filters."
          className="min-h-48"
        />
      ) : (
        children
      )}
    </section>
  )
}

/** Label for how a connection authenticated: OAuth or the API token's name. */
function getAuthLabel(
  connection: MCPClientConnectionRead,
  tokens: MCPPersonalAccessTokenRead[]
): string {
  if (connection.credential_type === "oauth_client") {
    return "OAuth"
  }
  const token = tokens.find((item) => item.key_id === connection.credential_id)
  return token?.name ?? connection.credential_id
}

function UserDetailPanel({
  user,
  canRevoke,
  onRevoke,
}: {
  user: MCPAccessUserRead
  canRevoke: boolean
  onRevoke: (token: MCPPersonalAccessTokenRead) => void
}) {
  const tokens = user.tokens ?? []
  const connections = user.connections ?? []

  return (
    <div className="border-t bg-background px-4 py-4">
      <div className="flex flex-col gap-6">
        <DetailSection
          icon={<PlugIcon className="size-3.5 text-muted-foreground" />}
          title="Connections"
          emptyMessage="No MCP client connections match the current filters."
          isEmpty={connections.length === 0}
        >
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="text-xs">MCP client</TableHead>
                <TableHead className="text-xs">IP address</TableHead>
                <TableHead className="text-xs">Auth</TableHead>
                <TableHead className="text-xs">First connected</TableHead>
                <TableHead className="text-xs">Last connected</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {connections.map((connection) => (
                <TableRow key={connection.id} className="hover:bg-transparent">
                  <TableCell className="text-xs font-medium">
                    {connection.client_name ?? "Unknown client"}
                    {connection.client_version ? (
                      <span className="ml-1.5 font-normal text-muted-foreground">
                        {connection.client_version}
                      </span>
                    ) : null}
                  </TableCell>
                  <TableCell className="font-mono text-xs text-muted-foreground">
                    {connection.ip_address ?? "Unknown"}
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    <span className="inline-flex items-center gap-1.5">
                      {connection.credential_type === "mcp_token" ? (
                        <KeyRoundIcon className="size-3 shrink-0" />
                      ) : (
                        <GlobeIcon className="size-3 shrink-0" />
                      )}
                      {getAuthLabel(connection, tokens)}
                    </span>
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    <Timestamp value={connection.first_seen_at} />
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    <Timestamp value={connection.last_seen_at} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </DetailSection>

        <DetailSection
          icon={<KeyRoundIcon className="size-3.5 text-muted-foreground" />}
          title="MCP API tokens"
          emptyMessage="No MCP API tokens match the current filters."
          isEmpty={tokens.length === 0}
        >
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="text-xs">Name</TableHead>
                <TableHead className="text-xs">Status</TableHead>
                <TableHead className="text-xs">Token</TableHead>
                <TableHead className="text-xs">Created</TableHead>
                <TableHead className="text-xs">Expires</TableHead>
                <TableHead className="text-xs">Last used</TableHead>
                <TableHead className="h-8 w-[40px]" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {tokens.map((token) => {
                const status = getTokenStatus(token)
                return (
                  <RowMenuTarget key={token.id}>
                    <TableRow className="hover:bg-transparent">
                      <TableCell className="text-xs font-medium">
                        {token.name}
                      </TableCell>
                      <TableCell>
                        <StatusBadge status={status} />
                      </TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {token.preview}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <Timestamp value={token.created_at} />
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <Timestamp value={token.expires_at} />
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <Timestamp value={token.last_used_at} />
                      </TableCell>
                      <TableCell className="text-right">
                        <RowMenu>
                          <RowMenuButton />
                          <RowMenuContent>
                            <RowMenuItem
                              className="text-destructive"
                              disabled={!canRevoke || status === "revoked"}
                              onClick={() => onRevoke(token)}
                            >
                              <CircleXIcon className="size-3.5 text-destructive" />
                              Revoke MCP token
                            </RowMenuItem>
                          </RowMenuContent>
                        </RowMenu>
                      </TableCell>
                    </TableRow>
                  </RowMenuTarget>
                )
              })}
            </TableBody>
          </Table>
        </DetailSection>
      </div>
    </div>
  )
}

/**
 * Workspace MCP access screen: one accordion per user with their MCP API
 * tokens and the MCP clients and IP addresses that connected by OAuth or token.
 */
export function WorkspaceMcpAccess() {
  const workspaceId = useWorkspaceId()
  const pathname = usePathname()
  const router = useRouter()
  const searchParams = useSearchParams()
  const { user: currentUser } = useAuth()
  const canManageAllUsers = useScopeCheck("workspace:update") === true
  const [createOpen, setCreateOpen] = useState(false)
  const [issuedCredential, setIssuedCredential] =
    useState<MCPPersonalAccessTokenIssueResponse | null>(null)
  const [revokeTarget, setRevokeTarget] = useState<{
    token: MCPPersonalAccessTokenRead
    email: string
  } | null>(null)
  const [searchQuery, setSearchQuery] = useState("")
  const [statusFilter, setStatusFilter] = useState<
    MultiFilterState<MCPAccessStatus>
  >(createDefaultStatusFilter)
  const [credentialFilter, setCredentialFilter] = useState<
    MultiFilterState<MCPCredentialType>
  >(createEmptyMultiFilter)
  const [expandedUserId, setExpandedUserId] = useState<string | null>(null)

  const serverStatus =
    statusFilter.mode === "include" && statusFilter.values.length === 1
      ? statusFilter.values[0]
      : undefined
  const serverCredentialType =
    credentialFilter.mode === "include" && credentialFilter.values.length === 1
      ? credentialFilter.values[0]
      : undefined

  const {
    users,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    createToken,
    createPending,
    revokeToken,
    revokePending,
  } = useWorkspaceMcpAccess(workspaceId, {
    status: serverStatus,
    credentialType: serverCredentialType,
  })

  const filteredUsers = useMemo(
    () =>
      users.filter((user) => {
        const userStatus: MCPAccessStatus = user.is_active
          ? "active"
          : "inactive"
        return (
          matchesMultiFilter(userStatus, statusFilter) &&
          matchesMultiFilter(getUserCredentialTypes(user), credentialFilter) &&
          userMatchesSearch(user, searchQuery)
        )
      }),
    [credentialFilter, searchQuery, statusFilter, users]
  )

  const hasFilterChips =
    isMultiFilterActive(statusFilter) || isMultiFilterActive(credentialFilter)
  const hasActiveFilters = searchQuery.trim().length > 0 || hasFilterChips

  const mcpFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <CircleDotIcon className="size-3.5 text-muted-foreground" />,
      options: STATUS_OPTIONS,
      value: statusFilter.values,
      onChange: (values) =>
        setStatusFilter((prev) => ({
          ...prev,
          values: values.filter(isAccessStatus),
        })),
    },
    {
      kind: "multi",
      key: "auth",
      label: "Auth",
      icon: <KeyRoundIcon className="size-3.5 text-muted-foreground" />,
      options: CREDENTIAL_OPTIONS,
      value: credentialFilter.values,
      onChange: (values) =>
        setCredentialFilter((prev) => ({
          ...prev,
          values: values.filter(isCredentialType),
        })),
    },
  ]

  const handleCreateSignalConsumed = useCallback(() => {
    if (!pathname || !searchParams?.get(CREATE_MCP_TOKEN_PARAM)) {
      return
    }
    const params = new URLSearchParams(searchParams.toString())
    params.delete(CREATE_MCP_TOKEN_PARAM)
    const next = params.toString()
    router.replace(next ? `${pathname}?${next}` : pathname, { scroll: false })
  }, [pathname, router, searchParams])

  useEffect(() => {
    if (!searchParams?.get(CREATE_MCP_TOKEN_PARAM)) {
      return
    }
    setCreateOpen(true)
    handleCreateSignalConsumed()
  }, [handleCreateSignalConsumed, searchParams])

  async function handleCreate(requestBody: MCPPersonalAccessTokenCreate) {
    try {
      const response = await createToken(requestBody)
      setIssuedCredential(response)
      setCreateOpen(false)
      toast({
        title: "MCP token created",
        description: "Copy the token now. It will not be shown again.",
      })
    } catch (createError) {
      toast({
        title: "Failed to create MCP token",
        description: getApiErrorDetail(createError) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  async function handleRevoke() {
    if (!revokeTarget) {
      return
    }
    try {
      await revokeToken(revokeTarget.token.id)
      toast({
        title: "MCP token revoked",
        description: `${revokeTarget.token.name} can no longer authenticate.`,
      })
      setRevokeTarget(null)
    } catch (revokeError) {
      toast({
        title: "Failed to revoke MCP token",
        description: getApiErrorDetail(revokeError) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  // Search only covers loaded pages, so keep this reachable with no matches.
  const loadMore = hasNextPage ? (
    <div className="px-4 py-3">
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={isFetchingNextPage}
        onClick={() => void fetchNextPage()}
      >
        {isFetchingNextPage ? "Loading..." : "Load more"}
      </Button>
    </div>
  ) : null

  function renderBody() {
    if (isLoading) {
      return (
        <div className="px-4 py-3 text-sm text-muted-foreground">
          Loading MCP access...
        </div>
      )
    }
    if (users.length === 0 && !hasActiveFilters) {
      return (
        <Empty className="h-full rounded-none border-0">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <TerminalIcon />
            </EmptyMedia>
            <EmptyTitle>No active MCP access</EmptyTitle>
            <EmptyDescription>
              Users appear here once they connect an MCP client.
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      )
    }
    if (filteredUsers.length === 0) {
      return (
        <div className="flex h-full flex-col">
          <Empty className="flex-1 rounded-none border-0">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <SearchIcon />
              </EmptyMedia>
              <EmptyTitle>No matching MCP access</EmptyTitle>
              <EmptyDescription>
                Adjust the search query or filters to find a user.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
          {loadMore}
        </div>
      )
    }
    return (
      <div className="divide-y divide-border/50">
        {filteredUsers.map((user) => {
          const isExpanded = expandedUserId === user.user_id
          const isOwnAccess = currentUser?.id === user.user_id
          function toggle() {
            setExpandedUserId(isExpanded ? null : user.user_id)
          }

          return (
            <div key={user.user_id}>
              <div
                className={cn(
                  "flex cursor-pointer items-center gap-3 px-3 py-2 text-left transition-colors",
                  "hover:bg-muted/50",
                  isExpanded && "bg-muted/30"
                )}
                role="button"
                tabIndex={0}
                onClick={toggle}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault()
                    toggle()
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
                  <div className="flex min-w-0 flex-1 items-center gap-2">
                    <UserIcon className="size-4 shrink-0 text-muted-foreground" />
                    <span
                      className="min-w-0 truncate text-xs font-medium"
                      title={user.email}
                    >
                      {user.email}
                    </span>
                  </div>

                  <div className="w-[90px] shrink-0">
                    <StatusBadge
                      status={user.is_active ? "active" : "inactive"}
                    />
                  </div>

                  <div className="flex w-[150px] shrink-0 items-center gap-2">
                    <CountBadge
                      label="MCP API tokens"
                      count={user.tokens?.length ?? 0}
                    >
                      <KeyRoundIcon className="size-3 shrink-0 text-muted-foreground" />
                    </CountBadge>
                    <CountBadge
                      label="connections"
                      count={user.connections?.length ?? 0}
                    >
                      <PlugIcon className="size-3 shrink-0 text-muted-foreground" />
                    </CountBadge>
                  </div>

                  <span
                    className="w-[200px] shrink-0 truncate text-xs text-muted-foreground"
                    title={formatFullTimestamp(user.last_connected_at)}
                  >
                    {user.last_connected_at
                      ? `Last connected ${formatRelativeTimestamp(user.last_connected_at)}`
                      : "Never connected"}
                  </span>
                </div>
              </div>

              {isExpanded ? (
                <UserDetailPanel
                  user={user}
                  canRevoke={isOwnAccess || canManageAllUsers}
                  onRevoke={(token) =>
                    setRevokeTarget({ token, email: user.email })
                  }
                />
              ) : null}
            </div>
          )
        })}

        {loadMore}
      </div>
    )
  }

  if (error) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading MCP access: ${error.message}`}
      />
    )
  }

  return (
    <div className="flex size-full flex-col">
      <div className="shrink-0">
        <PageToolbar
          actions={
            <span className="text-xs text-muted-foreground">
              {filteredUsers.length}{" "}
              {filteredUsers.length === 1 ? "user" : "users"}
            </span>
          }
        >
          <ListHeaderSearch
            placeholder="Search users, MCP clients, IP addresses..."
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
                  setCredentialFilter(createEmptyMultiFilter())
                }}
              />
            ) : undefined
          }
        >
          <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <legend className="sr-only">MCP access filters</legend>
            {isMultiFilterActive(statusFilter) ? (
              <CaseMultiFilterChip
                label="Status"
                noun="status"
                icon={
                  <CircleDotIcon className="size-3.5 text-muted-foreground" />
                }
                options={STATUS_OPTIONS}
                value={statusFilter.values}
                onChange={(values) =>
                  setStatusFilter((prev) => ({
                    ...prev,
                    values: values.filter(isAccessStatus),
                  }))
                }
                mode={statusFilter.mode}
                onModeChange={(mode) =>
                  setStatusFilter((prev) => ({ ...prev, mode }))
                }
              />
            ) : null}
            {isMultiFilterActive(credentialFilter) ? (
              <CaseMultiFilterChip
                label="Auth"
                noun="auth type"
                icon={
                  <KeyRoundIcon className="size-3.5 text-muted-foreground" />
                }
                options={CREDENTIAL_OPTIONS}
                value={credentialFilter.values}
                onChange={(values) =>
                  setCredentialFilter((prev) => ({
                    ...prev,
                    values: values.filter(isCredentialType),
                  }))
                }
                mode={credentialFilter.mode}
                onModeChange={(mode) =>
                  setCredentialFilter((prev) => ({ ...prev, mode }))
                }
              />
            ) : null}
            <CaseAddFilterMenu
              properties={mcpFilterProperties}
              showLabel={!hasFilterChips}
            />
          </fieldset>
        </PageFilterBar>
        <div className="flex h-9 items-center gap-3 border-b px-3 text-xs font-medium text-muted-foreground">
          <div className="w-7 shrink-0" />
          <div className="flex min-w-0 flex-1 items-center gap-3">
            <span className="min-w-0 flex-1">User</span>
            <span className="w-[90px] shrink-0">Status</span>
            <span className="w-[150px] shrink-0">Credentials</span>
            <span className="w-[200px] shrink-0">Last connected</span>
          </div>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">{renderBody()}</div>

      <CreateTokenDialog
        open={createOpen}
        pending={createPending}
        onOpenChange={setCreateOpen}
        onCreate={handleCreate}
      />
      <IssuedTokenDialog
        issuedCredential={issuedCredential}
        onClose={() => setIssuedCredential(null)}
      />
      <AlertDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => !open && setRevokeTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Revoke MCP token?</AlertDialogTitle>
            <AlertDialogDescription>
              This immediately prevents{" "}
              {revokeTarget?.token.name ?? "this token"}, owned by{" "}
              {revokeTarget?.email ?? "this user"}, from authenticating to the
              MCP server.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={revokePending}>
              Cancel
            </AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={revokePending}
              onClick={(event) => {
                event.preventDefault()
                void handleRevoke()
              }}
            >
              {revokePending ? "Revoking..." : "Revoke token"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
