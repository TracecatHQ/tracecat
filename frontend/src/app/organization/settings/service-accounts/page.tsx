"use client"

import { OrgSettingsServiceAccounts } from "@/components/organization/org-settings-service-accounts"
import { TablePage } from "@/components/page-toolbar"

export default function OrganizationServiceAccountsPage() {
  return (
    <TablePage>
      <OrgSettingsServiceAccounts />
    </TablePage>
  )
}
