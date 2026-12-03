"use client"

import { AlertTriangleIcon } from "lucide-react"
import { useSearchParams } from "next/navigation"
import { useEffect, useMemo, useRef, useState } from "react"
import { AdminTierOrganizationsPanel } from "@/components/admin/admin-tier-organizations-panel"
import { AdminTiersTable } from "@/components/admin/admin-tiers-table"
import { CreateTierDialog } from "@/components/admin/create-tier-dialog"
import { CenteredSpinner } from "@/components/loading/spinner"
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
      <div className="text-center text-muted-foreground">
        Failed to load tiers
      </div>
    )
  }

  return (
    <div className="size-full overflow-auto">
      <div className="container flex h-full max-w-[1000px] flex-col space-y-12 pb-12">
        <div className="flex w-full">
          <div className="items-start space-y-3 text-left">
            <h2 className="text-2xl font-semibold tracking-tight">Tiers</h2>
            <p className="text-base text-muted-foreground">
              Limits and features each organization gets from its tier.
            </p>
          </div>
          <div className="ml-auto flex items-center space-x-2">
            <CreateTierDialog />
          </div>
        </div>
        <Alert variant="warning">
          <AlertTriangleIcon className="size-4" />
          <AlertTitle>Enterprise license required</AlertTitle>
          <AlertDescription>
            All tier settings on this page are Enterprise-only and will be gated
            behind a license key in a future release.
          </AlertDescription>
        </Alert>
        <AdminTiersTable
          orgCountByTierId={orgsDataReady ? orgCountByTierId : undefined}
          overrideOrgCountByTierId={
            orgsDataReady ? overrideOrgCountByTierId : undefined
          }
          orgsUnavailable={Boolean(orgsLoadError)}
          selectedTierId={selectedTierId}
          onSelectTierOrgs={handleSelectTierFromTable}
        />
        <div ref={orgsPanelRef}>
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
      </div>
    </div>
  )
}
