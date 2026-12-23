"use client"

import { OrgSessionsTable } from "@/components/organization/org-sessions-table"
import { TablePage } from "@/components/page-toolbar"

export default function SessionsPage() {
  return (
    <TablePage>
      <OrgSessionsTable />
    </TablePage>
  )
}
