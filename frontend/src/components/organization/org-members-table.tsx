"use client"

import { DialogTrigger } from "@radix-ui/react-dialog"
import { DotsHorizontalIcon, PlusIcon } from "@radix-ui/react-icons"
import {
  CircleDotIcon,
  FolderIcon,
  GlobeIcon,
  type LucideIcon,
  MinusIcon,
  ShieldIcon,
  UserIcon,
  UsersIcon,
} from "lucide-react"
import { type ReactNode, useMemo, useRef, useState } from "react"
import {
  type GroupRoleAssignmentReadWithDetails,
  invitationsGetInvitationToken,
  type OrgMemberRead,
  rbacListAssignments,
  rbacReplaceUserAssignments,
  type UserRoleAssignmentReadWithDetails,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import {
  FilterResetButton,
  ListCount,
} from "@/components/dashboard/list-controls"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import { ChangeMemberEmailDialog } from "@/components/organization/change-member-email-dialog"
import { InviteMemberDialogButton } from "@/components/organization/invite-member-dialog"
import {
  RbacBadge,
  RbacCountBadge,
  RbacDetailRow,
  RbacListContainer,
  RbacListItem,
  RbacStatusBadge,
} from "@/components/organization/rbac-list-item"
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
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useEntitlements } from "@/hooks/use-entitlements"
import { getApiErrorDetail, getErrorStatus } from "@/lib/errors"
import { getRelativeTime } from "@/lib/event-history"
import {
  useAppInfo,
  useOrgMembers,
  useRbacRoles,
  useRbacUserAssignments,
  useWorkspaceManager,
} from "@/lib/hooks"
import { useQuery, useQueryClient } from "@/lib/query"
import {
  abbreviateName,
  abbreviateRoleName,
  organizationTier,
  rolesForScope,
} from "@/lib/rbac"
import { toast } from "../ui/use-toast"

/** Props for {@link OrgMembersTable}. */
export interface OrgMembersTableProps {
  /** Control that switches between the tables sharing this page. */
  viewSwitcher?: ReactNode
}

/** Organization members as a full-width table with search and invite. */
export function OrgMembersTable({ viewSwitcher }: OrgMembersTableProps) {
  const [selectedMember, setSelectedMember] = useState<OrgMemberRead | null>(
    null
  )
  const [isChangeRoleOpen, setIsChangeRoleOpen] = useState(false)
  const [isSavingRoles, setIsSavingRoles] = useState(false)
  const [isRemoveMemberOpen, setIsRemoveMemberOpen] = useState(false)
  const [removeConfirmationEmail, setRemoveConfirmationEmail] = useState("")
  const [isChangeEmailOpen, setIsChangeEmailOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState("")
  const [statusFilter, setStatusFilter] = useState<MultiFilterState<string>>(
    createEmptyMultiFilter
  )
  const [accessFilters, setAccessFilters] = useState<
    Record<string, MultiFilterState<string>>
  >({})
  const [expandedMember, setExpandedMember] = useState<string | null>(null)
  const { appInfo } = useAppInfo()
  const basicAuthEnabled =
    appInfo?.auth_allowed_types.includes("basic") ?? false
  const canChangeEmail =
    useScopeCheck("org:member:update") === true && basicAuthEnabled
  const canInviteMembers = useScopeCheck("org:member:invite") === true
  const canRemoveMembers = useScopeCheck("org:member:remove") === true
  const canReadRbac = useScopeCheck("org:rbac:read") === true
  const {
    orgMembers,
    deleteOrgMember,
    revokeInvitation,
    resendInvitation,
    resendInvitationIsPending,
  } = useOrgMembers()
  const { hasEntitlement, hasEntitlementData } = useEntitlements()
  const canReadGroups =
    canReadRbac && hasEntitlementData && hasEntitlement("rbac_addons")
  const roleMenuTrigger = useRef<HTMLButtonElement | null>(null)

  const accessColumns = useMemo(
    () => [
      ...(canReadRbac ? [ROLES_COLUMN, WORKSPACES_COLUMN] : []),
      ...(canReadGroups ? [GROUPS_COLUMN] : []),
    ],
    [canReadRbac, canReadGroups]
  )
  // Roles stay on the rows but are not offered as a filter.
  const filterColumns = accessColumns.filter(
    (column) => column.id !== ROLES_COLUMN.id
  )
  const handleRemoveMember = async () => {
    if (
      selectedMember?.user_id &&
      removeConfirmationEmail === selectedMember.email
    ) {
      try {
        await deleteOrgMember({
          userId: selectedMember.user_id,
        })
      } catch (error) {
        console.error("Failed to remove member", error)
      } finally {
        setSelectedMember(null)
        setRemoveConfirmationEmail("")
      }
    }
  }

  const handleRevokeInvitation = async () => {
    if (selectedMember?.invitation_id) {
      try {
        await revokeInvitation(selectedMember.invitation_id)
      } catch {
        // Error handled in hook
      } finally {
        setSelectedMember(null)
        setRemoveConfirmationEmail("")
      }
    }
  }

  const hasFilterChips =
    isMultiFilterActive(statusFilter) ||
    Object.values(accessFilters).some(isMultiFilterActive)
  const isFiltered = searchQuery.trim().length > 0 || hasFilterChips
  const statusOptions = useMemo(
    () =>
      STATUS_FILTERS.filter((option) => option.value !== ALL_VALUE).map(
        (option) => ({
          value: option.value,
          label: option.label,
        })
      ),
    []
  )
  const visibleMembers = useMemo(() => {
    const query = searchQuery.trim().toLowerCase()
    return (orgMembers ?? [])
      .filter((member) => {
        if (
          query &&
          !`${member.email} ${memberName(member)}`.toLowerCase().includes(query)
        ) {
          return false
        }
        if (!matchesMultiFilter(member.status, statusFilter)) {
          return false
        }
        return accessColumns.every((column) => {
          const filter = accessFilters[column.id]
          if (!filter || !isMultiFilterActive(filter)) {
            return true
          }
          const itemIds = column.getItems(member).map((item) => item.id)
          return matchesMultiFilter(itemIds, filter)
        })
      })
      .sort((a, b) => a.email.localeCompare(b.email))
  }, [orgMembers, searchQuery, statusFilter, accessFilters, accessColumns])

  const memberFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <CircleDotIcon className="size-3.5 text-muted-foreground" />,
      options: statusOptions,
      value: statusFilter.values,
      onChange: (values) => setStatusFilter((prev) => ({ ...prev, values })),
    },
    ...filterColumns.map((column): CaseFilterProperty => {
      const Icon = column.icon
      const filter = accessFilters[column.id] ?? createEmptyMultiFilter()
      return {
        kind: "multi",
        key: column.id,
        label: column.filterTitle,
        icon: <Icon className="size-3.5 text-muted-foreground" />,
        options: filterOptions(orgMembers ?? [], column.getItems),
        value: filter.values,
        onChange: (values) =>
          setAccessFilters((current) => ({
            ...current,
            [column.id]: {
              ...(current[column.id] ?? createEmptyMultiFilter()),
              values,
            },
          })),
      }
    }),
  ]

  function renderMemberActions(member: OrgMemberRead) {
    const isInvited = member.status === "invited"
    return (
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            variant="ghost"
            className="size-7 p-0 opacity-0 transition-opacity group-hover:opacity-100 data-[state=open]:opacity-100"
            onFocus={(event) => {
              roleMenuTrigger.current = event.currentTarget
            }}
            onPointerDown={(event) => {
              roleMenuTrigger.current = event.currentTarget
            }}
          >
            <span className="sr-only">Open menu</span>
            <DotsHorizontalIcon className="size-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {isInvited ? (
            <>
              {canInviteMembers && (
                <>
                  <DropdownMenuItem
                    onSelect={async () => {
                      if (!member.invitation_id) return
                      try {
                        const { token } = await invitationsGetInvitationToken({
                          invitationId: member.invitation_id,
                        })
                        const url = `${window.location.origin}/invitations/accept?token=${token}`
                        await navigator.clipboard.writeText(url)
                        toast({
                          title: "Copied",
                          description: "Invitation link copied to clipboard",
                        })
                      } catch {
                        toast({
                          title: "Error",
                          description: "Failed to copy invitation link",
                          variant: "destructive",
                        })
                      }
                    }}
                  >
                    Copy invitation link
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    disabled={resendInvitationIsPending}
                    onSelect={async () => {
                      if (!member.invitation_id) return
                      try {
                        await resendInvitation(member.invitation_id)
                        toast({
                          title: "Invitation email queued",
                          description: member.email,
                        })
                      } catch (error) {
                        if (getErrorStatus(error) === 409) {
                          toast({
                            title: "You just sent an invitation email",
                            description: "Please try again shortly.",
                          })
                          return
                        }
                        toast({
                          title: "Failed to resend invitation",
                          description: getApiErrorDetail(error) ?? undefined,
                          variant: "destructive",
                        })
                      }
                    }}
                  >
                    Resend invitation email
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <AlertDialogTrigger asChild>
                    <DropdownMenuItem
                      className="text-rose-500 focus:text-rose-600"
                      onSelect={() => setSelectedMember(member)}
                    >
                      Revoke invitation
                    </DropdownMenuItem>
                  </AlertDialogTrigger>
                </>
              )}
            </>
          ) : (
            <>
              <DropdownMenuItem
                onClick={() => {
                  if (member.user_id) {
                    navigator.clipboard.writeText(member.user_id)
                  }
                }}
              >
                Copy user ID
              </DropdownMenuItem>
              {(canReadRbac || canChangeEmail || canRemoveMembers) && (
                <DropdownMenuGroup>
                  {canReadRbac && (
                    <DialogTrigger asChild>
                      <DropdownMenuItem
                        onClick={() => {
                          setSelectedMember(member)
                          setIsChangeRoleOpen(true)
                        }}
                      >
                        Manage roles
                      </DropdownMenuItem>
                    </DialogTrigger>
                  )}
                  {canChangeEmail && (
                    <DropdownMenuItem
                      onSelect={() => {
                        setSelectedMember(member)
                        setIsChangeEmailOpen(true)
                      }}
                    >
                      Change email
                    </DropdownMenuItem>
                  )}
                  {canRemoveMembers && (
                    <>
                      {(canReadRbac || canChangeEmail) && (
                        <DropdownMenuSeparator />
                      )}
                      <AlertDialogTrigger asChild>
                        <DropdownMenuItem
                          className="text-rose-500 focus:text-rose-600"
                          onClick={() => {
                            setSelectedMember(member)
                            setRemoveConfirmationEmail("")
                          }}
                        >
                          Remove from organization
                        </DropdownMenuItem>
                      </AlertDialogTrigger>
                    </>
                  )}
                </DropdownMenuGroup>
              )}
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    )
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <ChangeMemberEmailDialog
        member={isChangeEmailOpen ? selectedMember : null}
        open={isChangeEmailOpen}
        onOpenChange={(open) => {
          setIsChangeEmailOpen(open)
          if (!open) setSelectedMember(null)
        }}
      />
      <Dialog
        open={isChangeRoleOpen}
        onOpenChange={(open) => {
          if (!isSavingRoles) setIsChangeRoleOpen(open)
        }}
      >
        <AlertDialog
          open={isRemoveMemberOpen}
          onOpenChange={(isOpen) => {
            setIsRemoveMemberOpen(isOpen)
            if (!isOpen) {
              setSelectedMember(null)
              setRemoveConfirmationEmail("")
            }
          }}
        >
          <div className="flex min-h-0 flex-1 flex-col">
            <HeaderActionsPortal>
              <InviteMemberDialogButton />
            </HeaderActionsPortal>
            <PageToolbar
              actions={
                <ListCount
                  count={visibleMembers.length}
                  label={visibleMembers.length === 1 ? "member" : "members"}
                />
              }
            >
              <ListHeaderSearch
                placeholder="Search members..."
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
              />
            </PageToolbar>
            <PageFilterBar
              className="flex-nowrap items-start"
              trailing={
                isFiltered ? (
                  <FilterResetButton
                    onReset={() => {
                      setSearchQuery("")
                      setStatusFilter(createEmptyMultiFilter())
                      setAccessFilters({})
                    }}
                  />
                ) : undefined
              }
            >
              <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                <legend className="sr-only">Member filters</legend>
                {viewSwitcher}
                {isMultiFilterActive(statusFilter) ? (
                  <CaseMultiFilterChip
                    label="Status"
                    noun="status"
                    icon={
                      <CircleDotIcon className="size-3.5 text-muted-foreground" />
                    }
                    options={statusOptions}
                    value={statusFilter.values}
                    onChange={(values) =>
                      setStatusFilter((prev) => ({ ...prev, values }))
                    }
                    mode={statusFilter.mode}
                    onModeChange={(mode) =>
                      setStatusFilter((prev) => ({ ...prev, mode }))
                    }
                  />
                ) : null}
                {filterColumns.map((column) => {
                  const filter = accessFilters[column.id]
                  if (!filter || !isMultiFilterActive(filter)) {
                    return null
                  }
                  const Icon = column.icon
                  return (
                    <CaseMultiFilterChip
                      key={column.id}
                      label={column.filterTitle}
                      noun={column.filterTitle.toLowerCase()}
                      icon={<Icon className="size-3.5 text-muted-foreground" />}
                      options={filterOptions(orgMembers ?? [], column.getItems)}
                      value={filter.values}
                      onChange={(values) =>
                        setAccessFilters((current) => ({
                          ...current,
                          [column.id]: {
                            ...(current[column.id] ?? createEmptyMultiFilter()),
                            values,
                          },
                        }))
                      }
                      mode={filter.mode}
                      onModeChange={(mode) =>
                        setAccessFilters((current) => ({
                          ...current,
                          [column.id]: {
                            ...(current[column.id] ?? createEmptyMultiFilter()),
                            mode,
                          },
                        }))
                      }
                    />
                  )
                })}
                <CaseAddFilterMenu
                  properties={memberFilterProperties}
                  showLabel={!hasFilterChips}
                />
              </fieldset>
            </PageFilterBar>
            {visibleMembers.length === 0 ? (
              <ListEmptyState
                icon={UsersIcon}
                title={isFiltered ? "No members found" : "No members yet"}
                description={
                  isFiltered
                    ? "No members found matching your criteria."
                    : "Invite a member to give them access to this organization."
                }
              />
            ) : (
              <RbacListContainer>
                {visibleMembers.map((member) => {
                  const memberKey = member.user_id ?? member.email
                  const name = memberName(member)
                  return (
                    <RbacListItem
                      key={memberKey}
                      icon={<UserIcon className="size-4" />}
                      title={member.email}
                      badges={
                        <>
                          {name ? (
                            <span className="truncate text-xs text-muted-foreground">
                              {name}
                            </span>
                          ) : null}
                          <RbacBadge>
                            {organizationTier(member.role_slug)}
                          </RbacBadge>
                          <RbacStatusBadge
                            label={capitalize(member.status)}
                            tone={
                              member.status === "active" ? "positive" : "muted"
                            }
                          />
                          {typeof member.mfa_enabled === "boolean" ? (
                            <RbacStatusBadge
                              label={member.mfa_enabled ? "MFA" : "No MFA"}
                              tone={member.mfa_enabled ? "positive" : "muted"}
                            />
                          ) : null}
                        </>
                      }
                      isExpanded={expandedMember === memberKey}
                      onExpandedChange={(expanded) =>
                        setExpandedMember(expanded ? memberKey : null)
                      }
                      trailing={
                        <>
                          {accessColumns.map((column) => (
                            <RbacCountBadge
                              key={column.id}
                              label={column.title.toLowerCase()}
                              count={column.getItems(member).length}
                            >
                              <column.icon className="size-3 shrink-0 text-muted-foreground" />
                            </RbacCountBadge>
                          ))}
                          <span
                            className="shrink-0 text-xs text-muted-foreground"
                            title={
                              member.last_login_at
                                ? new Date(
                                    member.last_login_at
                                  ).toLocaleString()
                                : undefined
                            }
                          >
                            {member.last_login_at
                              ? `Last login ${getRelativeTime(new Date(member.last_login_at))}`
                              : "Never logged in"}
                          </span>
                        </>
                      }
                      actions={renderMemberActions(member)}
                    >
                      <MemberDetails
                        member={member}
                        accessColumns={accessColumns}
                      />
                    </RbacListItem>
                  )
                })}
              </RbacListContainer>
            )}
          </div>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>
                {selectedMember?.status === "invited"
                  ? "Revoke invitation"
                  : "Remove user"}
              </AlertDialogTitle>
              <AlertDialogDescription>
                {selectedMember?.status === "invited"
                  ? `Are you sure you want to revoke the invitation for ${selectedMember?.email}? They will no longer be able to join this organization with this invitation.`
                  : `Are you sure you want to remove ${selectedMember?.email} from the organization? This revokes their sessions and removes their organization access.`}
              </AlertDialogDescription>
            </AlertDialogHeader>
            {selectedMember?.status !== "invited" && selectedMember && (
              <div className="flex flex-col gap-2">
                <Label htmlFor="remove-org-member-confirmation">
                  Type the user email to confirm
                </Label>
                <Input
                  id="remove-org-member-confirmation"
                  value={removeConfirmationEmail}
                  onChange={(event) =>
                    setRemoveConfirmationEmail(event.target.value)
                  }
                  placeholder={selectedMember.email}
                  autoComplete="off"
                  autoCapitalize="none"
                  spellCheck={false}
                />
              </div>
            )}
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction
                variant="destructive"
                disabled={
                  selectedMember?.status !== "invited" &&
                  removeConfirmationEmail !== selectedMember?.email
                }
                onClick={
                  selectedMember?.status === "invited"
                    ? handleRevokeInvitation
                    : handleRemoveMember
                }
              >
                {selectedMember?.status === "invited" ? "Revoke" : "Confirm"}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
        {isChangeRoleOpen && selectedMember && (
          <ManageUserRolesDialog
            key={selectedMember.user_id ?? selectedMember.email}
            member={selectedMember}
            onOpenChange={setIsChangeRoleOpen}
            onSavingChange={setIsSavingRoles}
            onCloseAutoFocus={(event) => {
              event.preventDefault()
              roleMenuTrigger.current?.focus()
            }}
          />
        )}
      </Dialog>
    </div>
  )
}

type NamedItem = { id: string; name: string }

type AccessColumn = {
  id: string
  title: string
  filterTitle: string
  icon: LucideIcon
  getItems: (member: OrgMemberRead) => NamedItem[]
  abbreviate: (name: string) => string
}

const ROLES_COLUMN: AccessColumn = {
  id: "roles",
  title: "Roles",
  filterTitle: "Role",
  icon: ShieldIcon,
  getItems: (member) => member.roles ?? [],
  abbreviate: abbreviateRoleName,
}

const WORKSPACES_COLUMN: AccessColumn = {
  id: "workspaces",
  title: "Workspace",
  filterTitle: "Workspace",
  icon: FolderIcon,
  getItems: (member) => member.workspaces ?? [],
  abbreviate: abbreviateName,
}

const GROUPS_COLUMN: AccessColumn = {
  id: "groups",
  title: "Groups",
  filterTitle: "Group",
  icon: UsersIcon,
  getItems: (member) => member.groups ?? [],
  abbreviate: abbreviateName,
}

const ALL_VALUE = "all"

type StatusFilter = typeof ALL_VALUE | OrgMemberRead["status"]

const STATUS_FILTERS: { value: StatusFilter; label: string }[] = [
  { value: ALL_VALUE, label: "All" },
  { value: "active", label: "Active" },
  { value: "invited", label: "Invited" },
  { value: "inactive", label: "Inactive" },
]

function memberName(member: OrgMemberRead): string {
  return [member.first_name, member.last_name].filter(Boolean).join(" ")
}

function capitalize(value: string): string {
  return value.charAt(0).toUpperCase() + value.slice(1)
}

/** What a member can reach, shown when their row is expanded. */
function MemberDetails({
  member,
  accessColumns,
}: {
  member: OrgMemberRead
  accessColumns: AccessColumn[]
}) {
  return (
    <div className="space-y-2">
      <RbacDetailRow label="Name">{memberName(member) || "-"}</RbacDetailRow>
      {accessColumns.map((column) => {
        const items = column.getItems(member)
        return (
          <RbacDetailRow key={column.id} label={column.title}>
            {items.length === 0 ? (
              <span className="text-muted-foreground">None</span>
            ) : (
              <div className="flex flex-wrap gap-1">
                {items.map((item) => (
                  <RbacBadge key={item.id}>{item.name}</RbacBadge>
                ))}
              </div>
            )}
          </RbacDetailRow>
        )
      })}
      {typeof member.mfa_enabled === "boolean" ? (
        <RbacDetailRow label="MFA">
          {member.mfa_enabled ? "Security key enrolled" : "Not set up"}
        </RbacDetailRow>
      ) : null}
      <RbacDetailRow label="Last login">
        {member.last_login_at
          ? new Date(member.last_login_at).toLocaleString()
          : "Never"}
      </RbacDetailRow>
    </div>
  )
}

function filterOptions(
  members: OrgMemberRead[],
  getItems: (member: OrgMemberRead) => NamedItem[]
) {
  const namesById = new Map(
    members.flatMap(getItems).map((item) => [item.id, item.name])
  )
  return [...namesById]
    .map(([value, label]) => ({ label, value }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

type DraftAssignment = Pick<
  UserRoleAssignmentReadWithDetails,
  "role_id" | "role_name" | "workspace_id" | "workspace_name"
>

async function readGroupAssignments(userId: string) {
  return (await rbacListAssignments({ userId })).items
}

/** Stage direct role edits while showing the group paths that retain access. */
export function ManageUserRolesDialog({
  member,
  onOpenChange,
  onSavingChange,
  onCloseAutoFocus,
}: {
  member: OrgMemberRead
  onOpenChange: (open: boolean) => void
  onSavingChange: (saving: boolean) => void
  onCloseAutoFocus?: (event: Event) => void
}) {
  const [roleId, setRoleId] = useState("")
  const [workspaceId, setWorkspaceId] = useState("org-wide")
  const [draft, setDraft] = useState<{
    original: UserRoleAssignmentReadWithDetails[]
    assignments: DraftAssignment[]
    groups: GroupRoleAssignmentReadWithDetails[] | null
  } | null>(null)
  const [isSaving, setIsSaving] = useState(false)
  const [isRemovalConfirmationOpen, setIsRemovalConfirmationOpen] =
    useState(false)
  const [saveError, setSaveError] = useState("")
  const userId = member.user_id ?? undefined
  const queryClient = useQueryClient()
  const canReadRbac = useScopeCheck("org:rbac:read") === true
  const canCreateAssignment = useScopeCheck("org:rbac:create") === true
  const canUpdateAssignment = useScopeCheck("org:rbac:update") === true
  const canDeleteAssignment = useScopeCheck("org:rbac:delete") === true
  const {
    userAssignments,
    isLoading: userAssignmentsIsLoading,
    error: userAssignmentsError,
  } = useRbacUserAssignments({
    userId,
    enabled: canReadRbac && Boolean(userId),
  })
  const {
    roles,
    isLoading: rolesIsLoading,
    error: rolesError,
  } = useRbacRoles({ enabled: canReadRbac })
  const { workspaces } = useWorkspaceManager()
  const { hasEntitlement, hasEntitlementData } = useEntitlements()
  const canReadGroups = hasEntitlementData && hasEntitlement("rbac_addons")
  const groupQueryKey = ["rbac-groups", "user-assignments", userId]
  const {
    data: groupAssignments = [],
    isLoading: groupsIsLoading,
    error: groupsError,
    isSuccess: groupsLoaded,
  } = useQuery({
    queryKey: groupQueryKey,
    queryFn: () => readGroupAssignments(userId!),
    enabled: canReadRbac && Boolean(userId) && canReadGroups,
    meta: { suppressErrorToast: true },
  })
  const ready =
    canReadRbac &&
    Boolean(userId) &&
    !userAssignmentsIsLoading &&
    !userAssignmentsError &&
    !rolesIsLoading &&
    !rolesError
  const groupAccessKnown = canReadGroups && groupsLoaded && !groupsError
  const assignments = draft?.assignments ?? userAssignments
  const original = draft?.original ?? userAssignments
  const visibleAssignments = assignments
  const visibleGroupAssignments = groupAssignments
  const selectedWorkspaceId = workspaceId === "org-wide" ? null : workspaceId
  const selectedOriginal = original.find(
    (assignment) => (assignment.workspace_id ?? null) === selectedWorkspaceId
  )
  const canAdd = selectedOriginal ? canUpdateAssignment : canCreateAssignment
  const updates = assignments.flatMap((assignment) => {
    const previous = original.find(
      (item) =>
        (item.workspace_id ?? null) === (assignment.workspace_id ?? null)
    )
    return previous && previous.role_id !== assignment.role_id
      ? [{ ...assignment, id: previous.id }]
      : []
  })
  const creates = assignments.filter(
    (assignment) =>
      !original.some(
        (item) =>
          (item.workspace_id ?? null) === (assignment.workspace_id ?? null)
      )
  )
  const deletes = original.filter(
    (assignment) =>
      !assignments.some(
        (item) =>
          (item.workspace_id ?? null) === (assignment.workspace_id ?? null)
      )
  )
  const hasChanges = updates.length + creates.length + deletes.length > 0
  // An empty final set is a valid save: the user stays a member on the floor.
  const leavesNoRoles =
    hasChanges &&
    visibleAssignments.length === 0 &&
    groupAccessKnown &&
    visibleGroupAssignments.length === 0
  const canSave =
    ready &&
    !isSaving &&
    (!updates.length || canUpdateAssignment) &&
    (!creates.length || canCreateAssignment) &&
    (!deletes.length || canDeleteAssignment)
  const removedRoles = deletes.map(
    (assignment) =>
      `${assignment.role_name} in ${assignment.workspace_name ?? "the organization"}`
  )

  function stageAssignments(next: DraftAssignment[]) {
    const groups = groupAccessKnown ? groupAssignments : null
    setDraft({
      original,
      assignments: next,
      groups: draft ? draft.groups : groups,
    })
    setSaveError("")
  }

  function handleAddRole() {
    const role = roles.find((item) => item.id === roleId)
    if (!ready || isSaving || !role || !canAdd) return
    const assignment = {
      role_id: role.id,
      role_name: role.name,
      workspace_id: selectedWorkspaceId,
      workspace_name: workspaces?.find(
        (workspace) => workspace.id === selectedWorkspaceId
      )?.name,
    }
    stageAssignments([
      ...assignments.filter(
        (item) => (item.workspace_id ?? null) !== selectedWorkspaceId
      ),
      assignment,
    ])
    setRoleId("")
  }

  function handleRemoveRole(assignment: DraftAssignment) {
    const previous = original.find(
      (item) =>
        (item.workspace_id ?? null) === (assignment.workspace_id ?? null)
    )
    const next = assignments.filter((item) => item !== assignment)
    // Removing an unsaved promotion or replacement undoes it; it must not
    // delete the persisted source assignment hidden underneath the draft.
    if (previous && previous.role_id !== assignment.role_id) next.push(previous)
    stageAssignments(next)
  }

  async function handleDone(removalConfirmed = false) {
    if (!hasChanges) {
      onOpenChange(false)
      return
    }
    if (!canSave || !userId || !draft) return
    if (!removalConfirmed && removedRoles.length > 0) {
      setIsRemovalConfirmationOpen(true)
      return
    }
    setIsSaving(true)
    onSavingChange(true)
    setSaveError("")
    try {
      await rbacReplaceUserAssignments({
        requestBody: {
          user_id: userId,
          assignments: assignments.map(({ role_id, workspace_id }) => ({
            role_id,
            workspace_id: workspace_id ?? null,
          })),
          expected_assignments: original,
          expected_group_assignments:
            draft.groups ?? (groupAccessKnown ? groupAssignments : null),
        },
      })
      await Promise.all([
        ...["rbac-user-assignments", "user-scopes", "org-members"].map((key) =>
          queryClient.invalidateQueries({ queryKey: [key] })
        ),
        queryClient.invalidateQueries({
          queryKey: ["workspace"],
          predicate: (query) => query.queryKey[2] === "members",
        }),
      ])
      onOpenChange(false)
    } catch (error) {
      setDraft(null)
      await queryClient.invalidateQueries({
        queryKey: ["rbac-user-assignments", userId],
      })
      await queryClient.invalidateQueries({ queryKey: groupQueryKey })
      setSaveError(
        error &&
          typeof error === "object" &&
          "status" in error &&
          error.status === 409
          ? "Roles or group access changed while this dialog was open. Review the current roles and try again."
          : "Changes could not be confirmed. Review the current roles before trying again."
      )
    } finally {
      setIsSaving(false)
      onSavingChange(false)
    }
  }

  return (
    <DialogContent
      size="lg"
      className="max-w-2xl"
      aria-describedby={undefined}
      onCloseAutoFocus={onCloseAutoFocus}
    >
      <DialogHeader>
        <DialogTitle>Manage roles - {member.email}</DialogTitle>
      </DialogHeader>
      <DialogBody>
        <div className="space-y-4 py-4">
          {(canCreateAssignment || canUpdateAssignment) && (
            <div className="space-y-2">
              <Label>Add role assignment</Label>
              <div className="flex gap-2">
                <Select
                  value={roleId}
                  onValueChange={setRoleId}
                  disabled={!ready || isSaving}
                >
                  <SelectTrigger className="min-w-0 flex-1" aria-label="Role">
                    <SelectValue placeholder="Select a role" />
                  </SelectTrigger>
                  <SelectContent>
                    {rolesForScope(roles, selectedWorkspaceId).map((role) => (
                      <SelectItem key={role.id} value={role.id}>
                        {role.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Select
                  value={workspaceId}
                  onValueChange={(value) => {
                    setWorkspaceId(value)
                    setRoleId("")
                  }}
                  disabled={!ready || isSaving}
                >
                  <SelectTrigger
                    className="w-[180px] min-w-0 shrink"
                    aria-label="Scope"
                  >
                    <SelectValue placeholder="Scope" />
                  </SelectTrigger>
                  <SelectContent className="max-w-[calc(100vw-2rem)]">
                    <SelectItem value="org-wide">Organization</SelectItem>
                    {workspaces?.map((workspace) => (
                      <SelectItem
                        key={workspace.id}
                        value={workspace.id}
                        className="break-words whitespace-normal"
                      >
                        {workspace.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Button
                  type="button"
                  aria-label="Add role"
                  onClick={handleAddRole}
                  disabled={!roleId || !ready || isSaving || !canAdd}
                >
                  <PlusIcon className="size-4" />
                </Button>
              </div>
            </div>
          )}
          <div className="space-y-2">
            <Label>
              Direct roles ({ready ? visibleAssignments.length : "…"})
            </Label>
            <ScrollArea className="h-[320px] rounded-md border">
              <div className="px-4 py-2">
                {ready &&
                  visibleAssignments.map((assignment) => (
                    <div
                      key={assignment.workspace_id ?? "org-wide"}
                      className="flex min-h-9 items-center justify-between gap-2 border-b py-1 last:border-0"
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <Badge variant="secondary">
                          {assignment.role_name}
                        </Badge>
                        <span className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
                          {assignment.workspace_id ? (
                            <FolderIcon className="size-3" />
                          ) : (
                            <GlobeIcon className="size-3" />
                          )}
                          {assignment.workspace_name ?? "Organization-wide"}
                        </span>
                      </div>
                      {(canDeleteAssignment ||
                        !original.some(
                          (item) =>
                            (item.workspace_id ?? null) ===
                              (assignment.workspace_id ?? null) &&
                            item.role_id === assignment.role_id
                        )) && (
                        <Button
                          variant="ghost"
                          size="sm"
                          aria-label={`Remove ${assignment.role_name} from ${assignment.workspace_name ?? "organization"}`}
                          onClick={() => handleRemoveRole(assignment)}
                          disabled={isSaving}
                          className="size-7 shrink-0 p-0 text-muted-foreground hover:text-foreground"
                        >
                          <MinusIcon className="size-4" />
                        </Button>
                      )}
                    </div>
                  ))}
                {ready && visibleAssignments.length === 0 && (
                  <p className="text-sm text-muted-foreground">
                    No direct roles
                  </p>
                )}
                {!ready && (
                  <p role="status" className="text-sm text-muted-foreground">
                    {userAssignmentsError || rolesError || groupsError
                      ? "Unable to load roles and group access. Close and reopen to retry."
                      : "Loading roles and group access…"}
                  </p>
                )}
              </div>
            </ScrollArea>
          </div>
          {ready && groupAccessKnown && visibleGroupAssignments.length > 0 && (
            <div className="space-y-2">
              <Label>Roles from groups</Label>
              <ScrollArea className="rounded-md border [&>[data-radix-scroll-area-viewport]]:max-h-[320px]">
                <div className="px-4 py-2">
                  {visibleGroupAssignments.map((assignment) => (
                    <div
                      key={assignment.id}
                      className="flex min-h-9 items-center justify-between gap-2 border-b py-1 last:border-0"
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <Badge variant="secondary">
                          {assignment.role_name}
                        </Badge>
                        <span className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
                          {assignment.workspace_id ? (
                            <FolderIcon className="size-3" />
                          ) : (
                            <GlobeIcon className="size-3" />
                          )}
                          {assignment.workspace_name ?? "Organization-wide"}
                        </span>
                      </div>
                      <span className="shrink-0 text-xs text-muted-foreground">
                        via {assignment.group_name}
                      </span>
                    </div>
                  ))}
                </div>
              </ScrollArea>
              <p className="text-xs text-muted-foreground">
                Manage these roles through the group.
              </p>
            </div>
          )}
          {ready && !groupAccessKnown && !groupsIsLoading && (
            <p role="status" className="text-sm text-muted-foreground">
              Group access cannot be checked. Only direct roles are shown.
            </p>
          )}
          {saveError && (
            <p role="alert" className="text-sm text-destructive">
              {saveError}
            </p>
          )}
        </div>
      </DialogBody>
      <DialogFooter>
        <Button
          size="sm"
          disabled={isSaving || (hasChanges && !canSave)}
          onClick={() => handleDone()}
        >
          {isSaving ? "Saving…" : "Done"}
        </Button>
      </DialogFooter>
      <AlertDialog
        open={isRemovalConfirmationOpen}
        onOpenChange={setIsRemovalConfirmationOpen}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Save role changes?</AlertDialogTitle>
            <AlertDialogDescription>
              This will remove {removedRoles.join(", ")} from {member.email}.
              {visibleGroupAssignments.length > 0 &&
                " Access from groups is unchanged."}
              {leavesNoRoles &&
                " This leaves the user with no roles. They stay a member with baseline access. Use Remove member to remove them."}
              {(updates.length > 0 || creates.length > 0) &&
                " Your other role changes will also be saved."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={!canSave}
              onClick={() => handleDone(true)}
            >
              Confirm changes
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </DialogContent>
  )
}
