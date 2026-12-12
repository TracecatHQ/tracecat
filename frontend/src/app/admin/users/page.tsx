"use client"

import { AdminUsersTable } from "@/components/admin/admin-users-table"
import { CenteredSpinner } from "@/components/loading/spinner"
import { SettingsPage } from "@/components/settings/settings-layout"
import { useAdminUsers } from "@/hooks/use-admin"

export default function AdminUsersPage() {
  const { isLoading, error } = useAdminUsers()

  if (isLoading) {
    return <CenteredSpinner />
  }

  if (error) {
    return (
      <div className="text-center text-muted-foreground">
        Failed to load users
      </div>
    )
  }

  return (
    <SettingsPage
      title="Users"
      description="Manage users and superuser access across the platform."
      width="wide"
    >
      <AdminUsersTable />
    </SettingsPage>
  )
}
