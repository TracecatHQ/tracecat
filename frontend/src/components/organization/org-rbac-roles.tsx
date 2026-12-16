"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { PlusIcon, ShieldIcon } from "lucide-react"
import type { ReactNode } from "react"
import { type MouseEvent, useMemo, useState } from "react"
import type { RoleReadWithScopes } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  RbacListContainer,
  RbacListEmpty,
  RbacListHeader,
  RbacListItem,
} from "@/components/organization/rbac-list-item"
import { RoleFormDialog } from "@/components/rbac/role-form-dialog"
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
import { Dialog, DialogTrigger } from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Skeleton } from "@/components/ui/skeleton"
import { useRbacRoles, useRbacScopes } from "@/lib/hooks"
import { groupScopesByResource } from "@/lib/rbac"

/** Props for {@link OrgRbacRoles}. */
export interface OrgRbacRolesProps {
  /** Control that switches between the tables sharing this page. */
  viewSwitcher?: ReactNode
}

export function OrgRbacRoles({ viewSwitcher }: OrgRbacRolesProps) {
  const [selectedRole, setSelectedRole] = useState<RoleReadWithScopes | null>(
    null
  )
  const [expandedRoleId, setExpandedRoleId] = useState<string | null>(null)
  const [isCreateOpen, setIsCreateOpen] = useState(false)
  const [isEditOpen, setIsEditOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState("")
  const [isDeleteOpen, setIsDeleteOpen] = useState(false)
  const {
    roles,
    isLoading,
    error,
    createRole,
    createRoleIsPending,
    updateRole,
    updateRoleIsPending,
    deleteRole,
    deleteRoleIsPending,
  } = useRbacRoles()

  const { scopes } = useRbacScopes({ includeSystem: true })
  const canCreateRole = useScopeCheck("org:rbac:create") === true
  const canUpdateRole = useScopeCheck("org:rbac:update") === true
  const canDeleteRole = useScopeCheck("org:rbac:delete") === true

  const filteredRoles = useMemo(() => {
    if (!searchQuery.trim()) return roles
    const query = searchQuery.toLowerCase()
    return roles.filter(
      (role) =>
        role.name.toLowerCase().includes(query) ||
        role.description?.toLowerCase().includes(query)
    )
  }, [roles, searchQuery])

  const handleCreateRole = async (
    name: string,
    description: string,
    scopeIds: string[]
  ) => {
    await createRole({
      name,
      description: description || undefined,
      scope_ids: scopeIds,
    })
    setIsCreateOpen(false)
  }

  const handleUpdateRole = async (
    roleId: string,
    name: string,
    description: string,
    scopeIds: string[]
  ) => {
    await updateRole({
      roleId,
      name,
      description: description || undefined,
      scope_ids: scopeIds,
    })
    setIsEditOpen(false)
    setSelectedRole(null)
  }

  const handleDeleteRole = async (event?: MouseEvent<HTMLButtonElement>) => {
    event?.preventDefault()
    if (selectedRole) {
      await deleteRole(selectedRole.id)
      setSelectedRole(null)
      setIsDeleteOpen(false)
    }
  }

  if (error) {
    return (
      <div className="flex items-center justify-center py-12 text-sm text-destructive">
        Failed to load roles
      </div>
    )
  }

  return (
    <Dialog
      open={isCreateOpen || isEditOpen}
      onOpenChange={(open) => {
        if (!open) {
          setIsCreateOpen(false)
          setIsEditOpen(false)
          setSelectedRole(null)
        }
      }}
    >
      <AlertDialog
        open={isDeleteOpen}
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            setSelectedRole(null)
            setIsDeleteOpen(false)
          } else {
            setIsDeleteOpen(true)
          }
        }}
      >
        <div className="flex flex-col">
          <RbacListHeader
            viewSwitcher={viewSwitcher}
            left={
              <ListHeaderSearch
                placeholder="Search roles..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
            }
            right={
              canCreateRole ? (
                <DialogTrigger asChild>
                  <Button
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() => setIsCreateOpen(true)}
                  >
                    <PlusIcon className="mr-1 size-3.5" />
                    Create role
                  </Button>
                </DialogTrigger>
              ) : null
            }
          />

          {isLoading ? (
            <RbacListContainer>
              {[1, 2, 3].map((i) => (
                <div
                  key={i}
                  className="flex items-center gap-3 px-3 py-2.5 border-b border-border/50 last:border-b-0"
                >
                  <Skeleton className="size-6" />
                  <Skeleton className="size-4" />
                  <div className="flex-1 space-y-1.5">
                    <Skeleton className="h-4 w-32" />
                    <Skeleton className="h-3 w-48" />
                  </div>
                </div>
              ))}
            </RbacListContainer>
          ) : filteredRoles.length === 0 ? (
            <RbacListContainer>
              <RbacListEmpty
                message={
                  searchQuery ? "No roles match your search" : "No roles found"
                }
              />
            </RbacListContainer>
          ) : (
            <RbacListContainer>
              {filteredRoles.map((role) => (
                <RoleListItem
                  key={role.id}
                  role={role}
                  isExpanded={expandedRoleId === role.id}
                  onExpandedChange={(expanded) =>
                    setExpandedRoleId(expanded ? role.id : null)
                  }
                  onEdit={() => {
                    setSelectedRole(role)
                    setIsEditOpen(true)
                  }}
                  onDelete={() => {
                    setSelectedRole(role)
                    setIsDeleteOpen(true)
                  }}
                  canUpdateRole={canUpdateRole}
                  canDeleteRole={canDeleteRole}
                />
              ))}
            </RbacListContainer>
          )}
        </div>

        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete role</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete the role{" "}
              <span className="font-semibold">{selectedRole?.name}</span>? This
              action cannot be undone. All group assignments using this role
              will be removed.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={handleDeleteRole}
              disabled={deleteRoleIsPending}
            >
              {deleteRoleIsPending ? "Deleting..." : "Delete"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {isCreateOpen && (
        <RoleFormDialog
          title="Create role"
          description="Create a new role with specific scopes. Roles can be assigned to groups to grant permissions."
          scopes={scopes ?? []}
          onSubmit={handleCreateRole}
          isPending={createRoleIsPending}
          onOpenChange={(open) => {
            if (!open) setIsCreateOpen(false)
          }}
        />
      )}

      {isEditOpen && selectedRole && (
        <RoleFormDialog
          title="Edit role"
          description="Update the role's name, description, and assigned scopes."
          scopes={scopes ?? []}
          initialData={selectedRole}
          onSubmit={(name, description, scopeIds) =>
            handleUpdateRole(selectedRole.id, name, description, scopeIds)
          }
          isPending={updateRoleIsPending}
          onOpenChange={(open) => {
            if (!open) {
              setIsEditOpen(false)
              setSelectedRole(null)
            }
          }}
        />
      )}
    </Dialog>
  )
}

function RoleListItem({
  role,
  isExpanded,
  onExpandedChange,
  onEdit,
  onDelete,
  canUpdateRole,
  canDeleteRole,
}: {
  role: RoleReadWithScopes
  isExpanded: boolean
  onExpandedChange: (expanded: boolean) => void
  onEdit: () => void
  onDelete: () => void
  canUpdateRole: boolean
  canDeleteRole: boolean
}) {
  const scopeCount = role.scopes?.length ?? 0
  return (
    <RbacListItem
      icon={<ShieldIcon className="size-4" />}
      title={role.name}
      badges={
        <>
          {role.is_system && (
            <Badge variant="outline" className="text-[10px]">
              Preset
            </Badge>
          )}
          <Badge variant="secondary" className="text-[10px]">
            {scopeCount} scope{scopeCount !== 1 && "s"}
          </Badge>
          {role.description && (
            <span
              className="min-w-0 flex-1 truncate text-xs text-muted-foreground"
              title={role.description}
            >
              {role.description}
            </span>
          )}
        </>
      }
      isExpanded={isExpanded}
      onExpandedChange={onExpandedChange}
      actions={
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost"
              className="size-8 p-0 opacity-0 transition-opacity group-hover:opacity-100 data-[state=open]:opacity-100"
            >
              <span className="sr-only">Open menu</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem
              onClick={() => navigator.clipboard.writeText(role.id)}
            >
              Copy role ID
            </DropdownMenuItem>
            {!role.is_system && (
              <>
                {(canUpdateRole || canDeleteRole) && <DropdownMenuSeparator />}
                {canUpdateRole && (
                  <DialogTrigger asChild>
                    <DropdownMenuItem onClick={onEdit}>
                      Edit role
                    </DropdownMenuItem>
                  </DialogTrigger>
                )}
                {canDeleteRole && (
                  <AlertDialogTrigger asChild>
                    <DropdownMenuItem
                      className="text-rose-500 focus:text-rose-600"
                      onClick={onDelete}
                    >
                      Delete
                    </DropdownMenuItem>
                  </AlertDialogTrigger>
                )}
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      }
    >
      <RoleDetails role={role} />
    </RbacListItem>
  )
}

function RoleDetails({ role }: { role: RoleReadWithScopes }) {
  const groupedScopes = useMemo(
    () => (role.scopes ? groupScopesByResource(role.scopes) : {}),
    [role.scopes]
  )

  if (!role.scopes || role.scopes.length === 0) {
    return <div className="text-xs text-muted-foreground">No scopes</div>
  }

  return (
    <div className="space-y-2">
      {Object.entries(groupedScopes).map(([resource, resourceScopes]) => (
        <div key={resource}>
          <div className="mb-1 text-xs font-medium text-muted-foreground">
            {resource}
          </div>
          <div className="flex flex-wrap gap-1">
            {resourceScopes.map((scope) => (
              <code
                key={scope.id}
                className="rounded bg-muted/60 px-1.5 py-0.5 text-[10px] font-mono"
              >
                {scope.action}
              </code>
            ))}
          </div>
        </div>
      ))}
    </div>
  )
}
