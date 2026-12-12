"use client"

import { Suspense } from "react"
import { AuthGuard } from "@/components/auth/auth-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AdminSidebar } from "@/components/sidebar/admin-sidebar"
import { usePlatformSettingsNav } from "@/components/sidebar/settings-nav"
import { SettingsShell } from "@/components/sidebar/settings-shell"
import {
  formatDocumentTitle,
  useDocumentTitle,
} from "@/hooks/use-document-title"
import { ScopeProvider } from "@/providers/scopes"

export default function AdminLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const activeTitle = usePlatformSettingsNav()
    .flatMap((item) => item.items ?? [item])
    .find((item) => item.isActive)?.title
  useDocumentTitle(formatDocumentTitle("Admin", activeTitle))
  return (
    <AuthGuard requireAuth requireSuperuser redirectTo="/workspaces">
      <ScopeProvider>
        <SettingsShell fallbackSidebar={<AdminSidebar />}>
          <Suspense fallback={<CenteredSpinner />}>{children}</Suspense>
        </SettingsShell>
      </ScopeProvider>
    </AuthGuard>
  )
}
