"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { ShieldIcon, UserIcon, UsersIcon } from "lucide-react"
import { useMemo, useState } from "react"
import type { WorkspaceMember, WorkspaceRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  FilterResetButton,
  IconFilterSelect,
  ListCount,
} from "@/components/dashboard/list-controls"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  RbacBadge,
  RbacDetailRow,
  RbacListContainer,
  RbacListItem,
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
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { toast } from "@/components/ui/use-toast"
import {
  useWorkspaceMembers,
  useWorkspaceMutations,
} from "@/hooks/use-workspace"
import { getApiErrorDetail } from "@/lib/errors"

const ALL_ROLES = "all"

function memberName(member: WorkspaceMember): string {
  return [member.first_name, member.last_name].filter(Boolean).join(" ")
}

/** Workspace members as a searchable list in the access list layout. */
export function WorkspaceMembersTable({
  workspace,
}: {
  workspace: WorkspaceRead
}) {
  const canRemoveMembers = useScopeCheck("workspace:member:remove")
  const [selectedUser, setSelectedUser] = useState<WorkspaceMember | null>(null)
  const [searchQuery, setSearchQuery] = useState("")
  const [expandedMember, setExpandedMember] = useState<string | null>(null)
  const [roleFilter, setRoleFilter] = useState(ALL_ROLES)
  const { removeMember } = useWorkspaceMutations()
  const { members, membersLoading, membersError } = useWorkspaceMembers(
    workspace.id
  )

  const roleOptions = useMemo(
    () => [
      { value: ALL_ROLES, label: "All" },
      ...[...new Set((members ?? []).map((member) => member.role_name))]
        .sort((a, b) => a.localeCompare(b))
        .map((role) => ({ value: role, label: role })),
    ],
    [members]
  )
  const isFiltered = searchQuery.trim().length > 0 || roleFilter !== ALL_ROLES
  const visibleMembers = useMemo(() => {
    const query = searchQuery.trim().toLowerCase()
    return (members ?? [])
      .filter((member) => {
        if (
          query &&
          !`${member.email} ${memberName(member)}`.toLowerCase().includes(query)
        ) {
          return false
        }
        return roleFilter === ALL_ROLES || member.role_name === roleFilter
      })
      .sort((a, b) => a.email.localeCompare(b.email))
  }, [members, searchQuery, roleFilter])

  function renderRows() {
    if (membersLoading) {
      return (
        <div className="flex min-h-64 flex-1 items-center justify-center">
          <CenteredSpinner />
        </div>
      )
    }
    if (membersError) {
      return (
        <div className="p-3">
          <AlertNotification
            level="error"
            message={`Error loading members: ${membersError.message}`}
          />
        </div>
      )
    }
    if (visibleMembers.length === 0) {
      return (
        <ListEmptyState
          icon={UsersIcon}
          title={isFiltered ? "No members found" : "No members yet"}
          description={
            isFiltered
              ? "No members found matching your criteria."
              : "Add a member to give them access to this workspace."
          }
        />
      )
    }
    return (
      <RbacListContainer>
        {visibleMembers.map((member) => (
          <RbacListItem
            key={member.user_id}
            icon={<UserIcon className="size-4" />}
            title={member.email}
            badges={
              <>
                {memberName(member) ? (
                  <span className="truncate text-xs text-muted-foreground">
                    {memberName(member)}
                  </span>
                ) : null}
                <RbacBadge className="capitalize">{member.role_name}</RbacBadge>
                {member.via_group ? (
                  <RbacBadge variant="preset">Via group</RbacBadge>
                ) : null}
              </>
            }
            isExpanded={expandedMember === member.user_id}
            onExpandedChange={(expanded) =>
              setExpandedMember(expanded ? member.user_id : null)
            }
            actions={
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="ghost"
                    className="size-7 p-0 opacity-0 transition-opacity group-hover:opacity-100 data-[state=open]:opacity-100"
                  >
                    <span className="sr-only">Open menu</span>
                    <DotsHorizontalIcon className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem
                    onClick={() =>
                      navigator.clipboard.writeText(member.user_id)
                    }
                  >
                    Copy user ID
                  </DropdownMenuItem>
                  {canRemoveMembers && (
                    <AlertDialogTrigger asChild>
                      <DropdownMenuItem
                        className="text-rose-500 focus:text-rose-600"
                        onClick={() => setSelectedUser(member)}
                      >
                        Remove from workspace
                      </DropdownMenuItem>
                    </AlertDialogTrigger>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            }
          >
            <div className="space-y-2">
              <RbacDetailRow label="Email">{member.email}</RbacDetailRow>
              <RbacDetailRow label="Name">
                {memberName(member) || "Not set"}
              </RbacDetailRow>
              <RbacDetailRow label="Role">
                <span className="capitalize">{member.role_name}</span>
              </RbacDetailRow>
              <RbacDetailRow label="Access">
                {member.via_group ? "Granted through a group" : "Direct"}
              </RbacDetailRow>
            </div>
          </RbacListItem>
        ))}
      </RbacListContainer>
    )
  }

  return (
    <AlertDialog
      onOpenChange={(isOpen) => {
        if (!isOpen) {
          setSelectedUser(null)
        }
      }}
    >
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
      <PageFilterBar>
        <IconFilterSelect
          label="Role"
          icon={ShieldIcon}
          value={roleFilter}
          options={roleOptions}
          onChange={setRoleFilter}
        />
        {isFiltered ? (
          <FilterResetButton
            onReset={() => {
              setSearchQuery("")
              setRoleFilter(ALL_ROLES)
            }}
          />
        ) : null}
      </PageFilterBar>
      {renderRows()}
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Remove user</AlertDialogTitle>
          <AlertDialogDescription>
            Are you sure you want to remove this user from the workspace? This
            action cannot be undone.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            onClick={async () => {
              if (selectedUser) {
                console.log("Removing member", selectedUser)
                try {
                  await removeMember(selectedUser.user_id)
                } catch (error) {
                  const description =
                    getApiErrorDetail(error) ??
                    "The request could not be completed."
                  console.error("Failed to remove member", error)
                  toast({
                    title: "Failed to remove member",
                    description,
                    variant: "destructive",
                  })
                }
              }
              setSelectedUser(null)
            }}
          >
            Confirm
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
