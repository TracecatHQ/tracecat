"use client"

import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { OrgMembersTable } from "@/components/organization/org-members-table"
import { OrgRbacGroups } from "@/components/organization/org-rbac-groups"
import { OrgRbacRoles } from "@/components/organization/org-rbac-roles"
import { TableViewSelect } from "@/components/organization/table-view-select"
import { TablePage } from "@/components/page-toolbar"
import { useEntitlements } from "@/hooks/use-entitlements"

const MEMBER_VIEWS = [
  { value: "members", label: "Members" },
  { value: "roles", label: "Roles" },
  { value: "groups", label: "Groups" },
] as const

type MemberView = (typeof MEMBER_VIEWS)[number]["value"]

export default function MembersPage() {
  const { hasEntitlement, isLoading } = useEntitlements()
  const canReadRbac = useScopeCheck("org:rbac:read")
  const [view, setView] = useState<MemberView>("members")
  const rbacEnabled = !isLoading && hasEntitlement("rbac_addons")

  if (rbacEnabled && canReadRbac === undefined) {
    return null
  }
  if (!rbacEnabled || canReadRbac !== true) {
    return (
      <TablePage>
        <OrgMembersTable />
      </TablePage>
    )
  }

  const viewSwitcher = (
    <TableViewSelect value={view} options={MEMBER_VIEWS} onChange={setView} />
  )
  return (
    <TablePage>
      {view === "members" && <OrgMembersTable viewSwitcher={viewSwitcher} />}
      {view === "roles" && <OrgRbacRoles viewSwitcher={viewSwitcher} />}
      {view === "groups" && <OrgRbacGroups viewSwitcher={viewSwitcher} />}
    </TablePage>
  )
}
