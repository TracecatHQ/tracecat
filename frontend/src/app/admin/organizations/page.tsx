"use client"

import { AdminOrganizationsTable } from "@/components/admin/admin-organizations-table"
import { CreateOrganizationDialog } from "@/components/admin/create-organization-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
import { SettingsPage } from "@/components/settings/settings-layout"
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
      <div className="text-center text-muted-foreground">
        Failed to load organizations
      </div>
    )
  }

  return (
    <SettingsPage
      title="Organizations"
      description="Manage organizations on the platform."
      width="wide"
      actions={multiTenantEnabled ? <CreateOrganizationDialog /> : null}
    >
      <AdminOrganizationsTable />
    </SettingsPage>
  )
}
