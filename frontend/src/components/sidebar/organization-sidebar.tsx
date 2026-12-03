"use client"

import {
  ChevronLeftIcon,
  GitBranchIcon,
  GlobeIcon,
  HistoryIcon,
  KeyRoundIcon,
  LockIcon,
  LogInIcon,
  LogsIcon,
  MousePointerClickIcon,
  PaletteIcon,
  RadioTowerIcon,
  RefreshCwIcon,
  Settings2,
  ShieldCheckIcon,
  UsersIcon,
  VaultIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import type * as React from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarRail,
} from "@/components/ui/sidebar"
import { useEntitlements } from "@/hooks/use-entitlements"

export function OrganizationSidebar({
  ...props
}: React.ComponentProps<typeof Sidebar>) {
  const pathname = usePathname()
  const { hasEntitlement } = useEntitlements()
  const customRegistryEnabled = hasEntitlement("custom_registry")
  const gitSyncEnabled = hasEntitlement("git_sync")
  const serviceAccountsEnabled = hasEntitlement("service_accounts")
  const externalSecretStoresEnabled = hasEntitlement("external_secret_stores")
  const rbacAddonsEnabled = hasEntitlement("rbac_addons")
  const customBrandingEnabled = hasEntitlement("custom_branding")

  // Scope checks for org sidebar items
  const canViewSecretStores = useScopeCheck("org:secret:read")
  const canViewSettings = useScopeCheck("org:settings:read")
  const canViewVcs = useScopeCheck("org:vcs:read")
  const canViewServiceAccounts = useScopeCheck("org:service_account:read")
  const canViewMembers = useScopeCheck("org:member:read")
  const canManageScim = useScopeCheck("org:scim:manage")

  const navCustomRegistry = [
    {
      title: "Repository",
      url: "/organization/settings/custom-registry",
      icon: GitBranchIcon,
      isActive: pathname === "/organization/settings/custom-registry",
      visible: canViewSettings === true,
      locked: !customRegistryEnabled,
    },
    {
      title: "Versions",
      url: "/organization/settings/custom-registry/versions",
      icon: HistoryIcon,
      isActive: pathname?.startsWith(
        "/organization/settings/custom-registry/versions"
      ),
      visible: canViewSettings === true,
      locked: !customRegistryEnabled,
    },
  ]

  interface OrgSettingsNavItem {
    title: string
    url: string
    icon: React.ComponentType<{ className?: string }>
    isActive: boolean | undefined
    visible: boolean
    locked: boolean
  }

  const navSettings: OrgSettingsNavItem[] = [
    {
      title: "SAML (SSO)",
      url: "/organization/settings/sso",
      icon: LockIcon,
      isActive: pathname?.includes("/organization/settings/sso"),
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "Domains",
      url: "/organization/settings/domains",
      icon: GlobeIcon,
      isActive: pathname?.includes("/organization/settings/domains"),
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "SCIM",
      url: "/organization/settings/scim",
      icon: RefreshCwIcon,
      isActive: pathname?.includes("/organization/settings/scim"),
      visible: canManageScim === true,
      locked: !rbacAddonsEnabled,
    },
    {
      title: "Secret stores",
      url: "/organization/settings/secret-stores",
      icon: VaultIcon,
      isActive: pathname?.includes("/organization/settings/secret-stores"),
      visible: canViewSecretStores === true,
      locked: !externalSecretStoresEnabled,
    },
    {
      title: "Application",
      url: "/organization/settings/app",
      icon: Settings2,
      isActive: pathname?.includes("/organization/settings/app"),
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "Branding",
      url: "/organization/settings/branding",
      icon: PaletteIcon,
      isActive: pathname?.includes("/organization/settings/branding"),
      visible: canViewSettings === true,
      locked: !customBrandingEnabled,
    },
    {
      title: "Audit Logs",
      url: "/organization/settings/audit",
      icon: LogsIcon,
      isActive: pathname?.includes("/organization/settings/audit"),
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "IP allowlist",
      url: "/organization/settings/security",
      icon: ShieldCheckIcon,
      isActive: pathname?.includes("/organization/settings/security"),
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "Git providers",
      url: "/organization/vcs",
      icon: GitBranchIcon,
      isActive: pathname?.includes("/organization/vcs"),
      visible: canViewVcs === true,
      locked: !gitSyncEnabled,
    },
    // MCP settings page not yet implemented — hidden until route exists
    // {
    //   title: "MCP",
    //   url: "/organization/settings/mcp",
    //   icon: LinkIcon,
    //   isActive: pathname?.includes("/organization/settings/mcp"),
    // },
  ]

  const navAgent = [
    {
      title: "Configuration",
      url: "/organization/settings/agent",
      icon: MousePointerClickIcon,
      isActive: pathname === "/organization/settings/agent",
      visible: canViewSettings === true,
      locked: false,
    },
    {
      title: "Telemetry",
      url: "/organization/settings/agent/telemetry",
      icon: RadioTowerIcon,
      isActive: pathname?.startsWith("/organization/settings/agent/telemetry"),
      visible: canViewSettings === true,
      locked: false,
    },
  ]

  const navManage = [
    {
      title: "Members",
      url: "/organization/members",
      icon: UsersIcon,
      isActive: pathname?.includes("/organization/members"),
      visible: canViewMembers === true,
    },
    {
      title: "Sessions",
      url: "/organization/sessions",
      icon: LogInIcon,
      isActive: pathname?.includes("/organization/sessions"),
      visible: canViewMembers === true,
    },
    {
      title: "Service accounts",
      url: "/organization/settings/service-accounts",
      icon: KeyRoundIcon,
      isActive: pathname?.includes("/organization/settings/service-accounts"),
      visible: canViewServiceAccounts === true && serviceAccountsEnabled,
    },
  ]

  return (
    <Sidebar collapsible="offcanvas" variant="inset" {...props}>
      <SidebarHeader>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton asChild>
              <Link href="/workspaces" className="text-muted-foreground">
                <ChevronLeftIcon />
                <span>Back to workspaces</span>
              </Link>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarHeader>
      <SidebarContent>
        {navSettings.some((item) => item.visible === true) && (
          <SidebarGroup>
            <SidebarGroupLabel>Settings</SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {navSettings
                  .filter((item) => item.visible === true)
                  .map((item) => (
                    <SidebarMenuItem key={item.title}>
                      <SidebarMenuButton asChild isActive={item.isActive}>
                        <Link href={item.url}>
                          <item.icon />
                          <span>{item.title}</span>
                        </Link>
                      </SidebarMenuButton>
                      {item.locked ? (
                        <SidebarMenuBadge>
                          <LockIcon aria-hidden="true" className="size-3.5" />
                          <span className="sr-only">Requires upgrade</span>
                        </SidebarMenuBadge>
                      ) : null}
                    </SidebarMenuItem>
                  ))}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        )}

        {navAgent.some((item) => item.visible === true) && (
          <SidebarGroup>
            <SidebarGroupLabel>Agent</SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {navAgent
                  .filter((item) => item.visible === true)
                  .map((item) => (
                    <SidebarMenuItem key={item.title}>
                      <SidebarMenuButton asChild isActive={item.isActive}>
                        <Link href={item.url}>
                          <item.icon />
                          <span>{item.title}</span>
                        </Link>
                      </SidebarMenuButton>
                    </SidebarMenuItem>
                  ))}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        )}

        {navCustomRegistry.some((item) => item.visible === true) && (
          <SidebarGroup>
            <SidebarGroupLabel>Custom registry</SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {navCustomRegistry
                  .filter((item) => item.visible === true)
                  .map((item) => (
                    <SidebarMenuItem key={item.title}>
                      <SidebarMenuButton asChild isActive={item.isActive}>
                        <Link href={item.url}>
                          <item.icon />
                          <span>{item.title}</span>
                        </Link>
                      </SidebarMenuButton>
                      {item.locked ? (
                        <SidebarMenuBadge>
                          <LockIcon aria-hidden="true" className="size-3.5" />
                          <span className="sr-only">Requires upgrade</span>
                        </SidebarMenuBadge>
                      ) : null}
                    </SidebarMenuItem>
                  ))}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        )}

        {navManage.some((item) => item.visible === true) && (
          <SidebarGroup>
            <SidebarGroupLabel>Manage</SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {navManage
                  .filter((item) => item.visible === true)
                  .map((item) => (
                    <SidebarMenuItem key={item.title}>
                      <SidebarMenuButton asChild isActive={item.isActive}>
                        <Link href={item.url}>
                          <item.icon />
                          <span>{item.title}</span>
                        </Link>
                      </SidebarMenuButton>
                    </SidebarMenuItem>
                  ))}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        )}
      </SidebarContent>
      <SidebarRail />
    </Sidebar>
  )
}
