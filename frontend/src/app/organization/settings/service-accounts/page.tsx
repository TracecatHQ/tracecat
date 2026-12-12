"use client"

import { Plus } from "lucide-react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { OrgSettingsServiceAccounts } from "@/components/organization/org-settings-service-accounts"
import { SettingsPage } from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"

const CREATE_SERVICE_ACCOUNT_PARAM = "createServiceAccount"

export default function OrganizationServiceAccountsPage() {
  const canCreateServiceAccounts = useScopeCheck("org:service_account:create")
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const router = useRouter()

  return (
    <SettingsPage
      title="Service accounts"
      description="Create and manage organization-scoped machine identities."
      width="wide"
      actions={
        canCreateServiceAccounts === true && pathname ? (
          <Button
            variant="outline"
            size="sm"
            className="h-7 bg-background"
            onClick={() => {
              const params = new URLSearchParams(searchParams?.toString())
              params.set(CREATE_SERVICE_ACCOUNT_PARAM, Date.now().toString())
              router.replace(`${pathname}?${params.toString()}`, {
                scroll: false,
              })
            }}
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            Create service account
          </Button>
        ) : null
      }
    >
      <OrgSettingsServiceAccounts />
    </SettingsPage>
  )
}
