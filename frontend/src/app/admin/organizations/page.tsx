"use client"

import { AdminOrganizationsTable } from "@/components/admin/admin-organizations-table"
import { CreateOrganizationDialog } from "@/components/admin/create-organization-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import { TablePage } from "@/components/page-toolbar"
import { useAdminOrganizations } from "@/hooks/use-admin"
import { useAppInfo } from "@/lib/hooks"

export default function AdminOrganizationsPage() {
  const { isLoading, error } = useAdminOrganizations()
  const { appInfo } = useAppInfo()
  const multiTenantEnabled = appInfo?.ee_multi_tenant === true

  if (isLoading) {
    return <CenteredSpinner />
  }

  if (error) {
    return (
      <div className="p-6 text-center text-sm text-muted-foreground">
        Failed to load organizations
      </div>
    )
  }

  return (
    <TablePage>
      {multiTenantEnabled ? (
        <HeaderActionsPortal>
          <CreateOrganizationDialog />
        </HeaderActionsPortal>
      ) : null}
      <AdminOrganizationsTable />
    </TablePage>
  )
}
