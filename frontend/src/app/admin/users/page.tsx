"use client"

import { AdminUsersTable } from "@/components/admin/admin-users-table"
import { CenteredSpinner } from "@/components/loading/spinner"
import { TablePage } from "@/components/page-toolbar"
import { useAdminUsers } from "@/hooks/use-admin"

export default function AdminUsersPage() {
  const { isLoading, error } = useAdminUsers()

  if (isLoading) {
    return <CenteredSpinner />
  }

  if (error) {
    return (
      <div className="p-6 text-center text-sm text-muted-foreground">
        Failed to load users
      </div>
    )
  }

  return (
    <TablePage>
      <AdminUsersTable />
    </TablePage>
  )
}
