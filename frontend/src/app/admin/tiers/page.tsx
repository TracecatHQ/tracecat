"use client"

import { useMemo } from "react"
import { AdminTiersTable } from "@/components/admin/admin-tiers-table"
import { CreateTierDialog } from "@/components/admin/create-tier-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import { TablePage } from "@/components/page-toolbar"
import {
  useAdminOrganizations,
  useAdminOrgTiers,
  useAdminTiers,
} from "@/hooks/use-admin"
import { resolveOrgTierAssignments } from "@/lib/tier-limits"

/** Admin page for managing tiers and their limits. */
export default function AdminTiersPage() {
  const { tiers, isLoading, error } = useAdminTiers(true)
  const {
    organizations,
    isLoading: orgsLoading,
    error: orgsError,
  } = useAdminOrganizations()
  const {
    orgTiers,
    isLoading: orgTiersLoading,
    error: orgTiersError,
  } = useAdminOrgTiers()

  const orgsLoadError = orgsError ?? orgTiersError
  const orgsDataReady = !orgsLoading && !orgTiersLoading && !orgsLoadError

  const { orgCountByTierId, overrideOrgCountByTierId } = useMemo(
    () =>
      orgsDataReady
        ? resolveOrgTierAssignments(organizations ?? [], orgTiers, tiers ?? [])
        : {
            orgCountByTierId: new Map<string, number>(),
            overrideOrgCountByTierId: new Map<string, number>(),
          },
    [orgsDataReady, organizations, orgTiers, tiers]
  )

  if (isLoading) {
    return <CenteredSpinner />
  }

  if (error) {
    return (
      <div className="p-6 text-center text-sm text-muted-foreground">
        Failed to load tiers
      </div>
    )
  }

  return (
    <TablePage>
      <HeaderActionsPortal>
        <CreateTierDialog />
      </HeaderActionsPortal>
      <AdminTiersTable
        orgCountByTierId={orgsDataReady ? orgCountByTierId : undefined}
        overrideOrgCountByTierId={
          orgsDataReady ? overrideOrgCountByTierId : undefined
        }
        orgsUnavailable={Boolean(orgsLoadError)}
      />
    </TablePage>
  )
}
