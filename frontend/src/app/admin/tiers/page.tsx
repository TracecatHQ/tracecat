"use client"

import { AlertTriangleIcon } from "lucide-react"
import { useSearchParams } from "next/navigation"
import { useEffect, useMemo, useRef, useState } from "react"
import { AdminTierOrganizationsPanel } from "@/components/admin/admin-tier-organizations-panel"
import { AdminTiersTable } from "@/components/admin/admin-tiers-table"
import { CreateTierDialog } from "@/components/admin/create-tier-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
import { TablePage } from "@/components/page-toolbar"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import {
  useAdminOrganizations,
  useAdminOrgTiers,
  useAdminTiers,
} from "@/hooks/use-admin"
import { resolveOrgTierAssignments } from "@/lib/tier-limits"

/** Admin page for managing tiers, concurrency limits, and organization assignments. */
export default function AdminTiersPage() {
  const searchParams = useSearchParams()
  const tierFromUrl = searchParams.get("tier")
  const [selectedTierId, setSelectedTierId] = useState<string | null>(
    tierFromUrl
  )
  const orgsPanelRef = useRef<HTMLDivElement | null>(null)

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

  useEffect(() => {
    setSelectedTierId(tierFromUrl)
  }, [tierFromUrl])

  const { orgSummaries, orgCountByTierId, overrideOrgCountByTierId } = useMemo(
    () =>
      orgsDataReady
        ? resolveOrgTierAssignments(organizations ?? [], orgTiers, tiers ?? [])
        : {
            orgSummaries: [],
            orgCountByTierId: new Map<string, number>(),
            overrideOrgCountByTierId: new Map<string, number>(),
            defaultTier: null,
          },
    [orgsDataReady, organizations, orgTiers, tiers]
  )

  function handleSelectTierFromTable(tierId: string) {
    setSelectedTierId(tierId)
    orgsPanelRef.current?.scrollIntoView({ behavior: "smooth", block: "start" })
  }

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
      <AdminTiersTable
        orgCountByTierId={orgsDataReady ? orgCountByTierId : undefined}
        overrideOrgCountByTierId={
          orgsDataReady ? overrideOrgCountByTierId : undefined
        }
        orgsUnavailable={Boolean(orgsLoadError)}
        selectedTierId={selectedTierId}
        onSelectTierOrgs={handleSelectTierFromTable}
        actions={<CreateTierDialog />}
        notice={
          <Alert variant="warning">
            <AlertTriangleIcon className="size-4" />
            <AlertTitle>Enterprise license required</AlertTitle>
            <AlertDescription>
              All tier settings on this page are Enterprise-only and will be
              gated behind a license key in a future release.
            </AlertDescription>
          </Alert>
        }
      />
      <div ref={orgsPanelRef} className="px-4 py-6">
        <AdminTierOrganizationsPanel
          tiers={tiers ?? []}
          orgSummaries={orgSummaries}
          orgCountByTierId={orgsDataReady ? orgCountByTierId : undefined}
          selectedTierId={selectedTierId}
          onSelectTier={setSelectedTierId}
          isLoading={orgsLoading || orgTiersLoading}
          error={orgsLoadError}
        />
      </div>
    </TablePage>
  )
}
