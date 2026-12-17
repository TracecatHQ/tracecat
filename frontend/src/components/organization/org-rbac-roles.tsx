"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { PlusIcon, ShieldIcon } from "lucide-react"
import type { ReactNode } from "react"
import { type MouseEvent, useMemo, useState } from "react"
import type { RoleReadWithScopes } from "@/client"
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
import { ListHeaderSearch } from "@/components/list-header-search"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import {
  RbacBadge,
  RbacDetailRow,
  RbacListContainer,
  RbacListEmpty,
  RbacListItem,
} from "@/components/organization/rbac-list-item"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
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

type RoleTypeValue = "preset" | "custom"

const ROLE_TYPE_OPTIONS: ReadonlyArray<{
  value: RoleTypeValue
  label: string
}> = [
  { value: "preset", label: "Preset" },
  { value: "custom", label: "Custom" },
]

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
  const [typeFilter, setTypeFilter] = useState<MultiFilterState<RoleTypeValue>>(
    createEmptyMultiFilter
  )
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

  const isFiltered =
    searchQuery.trim().length > 0 || isMultiFilterActive(typeFilter)
  const filteredRoles = useMemo(() => {
    const query = searchQuery.trim().toLowerCase()
    return roles.filter((role) => {
      const roleType: RoleTypeValue = role.is_system ? "preset" : "custom"
      if (!matchesMultiFilter(roleType, typeFilter)) {
        return false
      }
      return (
        !query ||
        role.name.toLowerCase().includes(query) ||
        role.description?.toLowerCase().includes(query) === true
      )
    })
  }, [roles, searchQuery, typeFilter])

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
          {canCreateRole ? (
            <HeaderActionsPortal>
              <Button
                variant="outline"
                size="sm"
                className="h-7 bg-background text-xs"
                onClick={() => setIsCreateOpen(true)}
              >
                <PlusIcon className="mr-1 size-3.5" />
                Create role
              </Button>
            </HeaderActionsPortal>
          ) : null}
          <PageToolbar
            actions={
              <ListCount
                count={filteredRoles.length}
                label={filteredRoles.length === 1 ? "role" : "roles"}
              />
            }
          >
            <ListHeaderSearch
              placeholder="Search roles..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </PageToolbar>
          <PageFilterBar
            className="flex-nowrap items-start"
            trailing={
              isFiltered ? (
                <FilterResetButton
                  onReset={() => {
                    setSearchQuery("")
                    setTypeFilter(createEmptyMultiFilter())
                  }}
                />
              ) : undefined
            }
          >
            <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
              <legend className="sr-only">Role filters</legend>
              {viewSwitcher}
              {isMultiFilterActive(typeFilter) ? (
                <CaseMultiFilterChip
                  label="Type"
                  noun="type"
                  icon={
                    <ShieldIcon className="size-3.5 text-muted-foreground" />
                  }
                  options={[...ROLE_TYPE_OPTIONS]}
                  value={typeFilter.values}
                  onChange={(values) =>
                    setTypeFilter((prev) => ({
                      ...prev,
                      values: values.filter(
                        (v): v is RoleTypeValue =>
                          v === "preset" || v === "custom"
                      ),
                    }))
                  }
                  mode={typeFilter.mode}
                  onModeChange={(mode) =>
                    setTypeFilter((prev) => ({ ...prev, mode }))
                  }
                />
              ) : null}
              <CaseAddFilterMenu
                properties={
                  [
                    {
                      kind: "multi",
                      key: "type",
                      label: "Type",
                      icon: (
                        <ShieldIcon className="size-3.5 text-muted-foreground" />
                      ),
                      options: [...ROLE_TYPE_OPTIONS],
                      value: typeFilter.values,
                      onChange: (values) =>
                        setTypeFilter((prev) => ({
                          ...prev,
                          values: values.filter(
                            (v): v is RoleTypeValue =>
                              v === "preset" || v === "custom"
                          ),
                        })),
                    },
                  ] satisfies CaseFilterProperty[]
                }
                showLabel={!isMultiFilterActive(typeFilter)}
              />
            </fieldset>
          </PageFilterBar>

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
                  isFiltered ? "No roles match your search" : "No roles found"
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
        <RbacBadge variant={role.is_system ? "preset" : "default"}>
          {role.is_system ? "Preset" : "Custom"}
        </RbacBadge>
      }
      trailing={
        <RbacBadge>
          {scopeCount} {scopeCount === 1 ? "scope" : "scopes"}
        </RbacBadge>
      }
      isExpanded={isExpanded}
      onExpandedChange={onExpandedChange}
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

  return (
    <div className="space-y-2">
      {role.description ? (
        <RbacDetailRow label="Description">{role.description}</RbacDetailRow>
      ) : null}
      {Object.entries(groupedScopes).map(([resource, resourceScopes]) => (
        <RbacDetailRow key={resource} label={resource}>
          <div className="flex flex-wrap gap-1">
            {resourceScopes.map((scope) => (
              <RbacBadge key={scope.id}>{scope.action}</RbacBadge>
            ))}
          </div>
        </RbacDetailRow>
      ))}
      {role.scopes?.length ? null : (
        <RbacDetailRow label="Scopes">None</RbacDetailRow>
      )}
    </div>
  )
}
