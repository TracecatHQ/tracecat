"use client"

import { OrgSettingsDomains } from "@/components/organization/org-settings-domains"
import { TablePage } from "@/components/page-toolbar"

export default function DomainsSettingsPage() {
  return (
    <TablePage>
      <OrgSettingsDomains />
    </TablePage>
  )
}
