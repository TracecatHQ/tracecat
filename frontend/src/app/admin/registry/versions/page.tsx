"use client"

import { PlatformRegistryVersionsTable } from "@/components/admin/platform-registry-versions-table"
import { TablePage } from "@/components/page-toolbar"

export default function AdminRegistryVersionsPage() {
  return (
    <TablePage>
      <PlatformRegistryVersionsTable />
    </TablePage>
  )
}
