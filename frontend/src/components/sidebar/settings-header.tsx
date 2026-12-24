"use client"

import { usePathname } from "next/navigation"
import { HeaderActionsSlot } from "@/components/nav/header-actions-slot"
import {
  ScopeBreadcrumb,
  type ScopeCrumb,
} from "@/components/nav/scope-breadcrumb"
import {
  type SettingsNavItem,
  useOrganizationSettingsNav,
  usePlatformSettingsNav,
} from "@/components/sidebar/settings-nav"
import { SidebarTrigger } from "@/components/ui/sidebar"
import { useOrganization } from "@/hooks/use-organization"

function activeCrumbs(items: SettingsNavItem[]): ScopeCrumb[] {
  for (const item of items) {
    const child = item.items?.find((subItem) => subItem.isActive)
    if (child) {
      return [{ label: item.title, href: item.url }, { label: child.title }]
    }
    if (item.isActive) {
      if (item.breadcrumbGroup) {
        return [{ label: item.breadcrumbGroup }, { label: item.title }]
      }
      return [{ label: item.title }]
    }
  }
  return []
}

/**
 * Top bar of the organization and platform settings routes: the same
 * breadcrumb bar workspace pages have, scoped to the organization or platform.
 */
export function SettingsHeader() {
  const pathname = usePathname()
  const isPlatform = pathname?.startsWith("/admin") === true
  const { organization } = useOrganization({ enabled: !isPlatform })
  const organizationItems = useOrganizationSettingsNav()
  const platformItems = usePlatformSettingsNav()
  const navCrumbs = activeCrumbs(isPlatform ? platformItems : organizationItems)
  // Access control is reached from Members and has no sidebar item.
  const crumbs =
    navCrumbs.length === 0 &&
    pathname?.startsWith("/organization/settings/rbac") === true
      ? [{ label: "Access control" }]
      : navCrumbs

  return (
    <header className="flex h-10 shrink-0 items-center gap-3 border-b pl-[18px] pr-3">
      <SidebarTrigger className="h-7 w-7 flex-shrink-0 md:hidden" />
      <ScopeBreadcrumb
        scope={
          isPlatform
            ? ["Platform"]
            : [{ kind: "organization", label: organization?.name }]
        }
        crumbs={[{ label: "Settings" }, ...crumbs]}
      />
      <div className="ml-auto flex shrink-0 items-center gap-2">
        <HeaderActionsSlot />
      </div>
    </header>
  )
}
