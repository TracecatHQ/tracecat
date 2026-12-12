"use client"

import { usePathname } from "next/navigation"
import { Suspense } from "react"
import { AuthGuard } from "@/components/auth/auth-guard"
import { OrganizationBrandingStyle } from "@/components/branding/branding-style"
import { CommandPalette } from "@/components/command-palette/command-palette"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrganizationSidebar } from "@/components/sidebar/organization-sidebar"
import { SettingsShell } from "@/components/sidebar/settings-shell"
import { ScopeProvider } from "@/providers/scopes"

export default function OrganizationLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const pathname = usePathname()
  let orgAdminScope = "org:update"
  if (pathname === "/organization/settings/scim") {
    orgAdminScope = "org:scim:manage"
  } else if (pathname === "/organization/vcs") {
    orgAdminScope = "org:vcs:read"
  }
  return (
    <ScopeProvider>
      <AuthGuard requireAuth requireOrgAdmin orgAdminScope={orgAdminScope}>
        <OrganizationBrandingStyle />
        <SettingsShell fallbackSidebar={<OrganizationSidebar />}>
          <Suspense fallback={<CenteredSpinner />}>{children}</Suspense>
        </SettingsShell>
        <CommandPalette />
      </AuthGuard>
    </ScopeProvider>
  )
}
