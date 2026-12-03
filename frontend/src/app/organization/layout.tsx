"use client"

import { usePathname } from "next/navigation"
import { Suspense } from "react"
import { AuthGuard } from "@/components/auth/auth-guard"
import { OrganizationBrandingStyle } from "@/components/branding/branding-style"
import { CommandPalette } from "@/components/command-palette/command-palette"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrganizationSidebar } from "@/components/sidebar/organization-sidebar"
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar"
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
        <SidebarProvider>
          <OrganizationSidebar />
          <SidebarInset>
            <div className="flex h-full flex-1 flex-col">
              <div className="flex-1 overflow-auto">
                <div className="container py-16">
                  <Suspense fallback={<CenteredSpinner />}>{children}</Suspense>
                </div>
              </div>
            </div>
          </SidebarInset>
        </SidebarProvider>
        <CommandPalette />
      </AuthGuard>
    </ScopeProvider>
  )
}
