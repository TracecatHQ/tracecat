"use client"

import { useRouter } from "next/navigation"
import { useEffect, useState } from "react"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgRbacAssignments } from "@/components/organization/org-rbac-assignments"
import { OrgRbacGroups } from "@/components/organization/org-rbac-groups"
import { OrgRbacRoles } from "@/components/organization/org-rbac-roles"
import { OrgRbacScopes } from "@/components/organization/org-rbac-scopes"
import { OrgRbacUserAssignments } from "@/components/organization/org-rbac-user-assignments"
import { TableViewSelect } from "@/components/organization/table-view-select"
import { TablePage } from "@/components/page-toolbar"
import { useEntitlements } from "@/hooks/use-entitlements"

const RBAC_VIEWS = [
  { value: "roles", label: "Roles" },
  { value: "groups", label: "Groups" },
  { value: "assignments", label: "Group assignments" },
  { value: "user-assignments", label: "User assignments" },
  { value: "scopes", label: "Scopes" },
] as const

type RbacView = (typeof RBAC_VIEWS)[number]["value"]

export default function RbacSettingsPage() {
  const router = useRouter()
  const { hasEntitlement, isLoading } = useEntitlements()
  const rbacEnabled = hasEntitlement("rbac_addons")
  const [view, setView] = useState<RbacView>("roles")

  useEffect(() => {
    if (!isLoading && !rbacEnabled) {
      router.replace("/organization/members")
    }
  }, [isLoading, rbacEnabled, router])

  if (isLoading || !rbacEnabled) {
    return <CenteredSpinner />
  }

  const viewSwitcher = (
    <TableViewSelect value={view} options={RBAC_VIEWS} onChange={setView} />
  )
  return (
    <TablePage>
      {view === "roles" && <OrgRbacRoles viewSwitcher={viewSwitcher} />}
      {view === "groups" && <OrgRbacGroups viewSwitcher={viewSwitcher} />}
      {view === "assignments" && (
        <OrgRbacAssignments viewSwitcher={viewSwitcher} />
      )}
      {view === "user-assignments" && (
        <OrgRbacUserAssignments viewSwitcher={viewSwitcher} />
      )}
      {view === "scopes" && <OrgRbacScopes viewSwitcher={viewSwitcher} />}
    </TablePage>
  )
}
