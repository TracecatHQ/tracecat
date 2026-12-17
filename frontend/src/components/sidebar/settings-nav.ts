import {
  BookOpenIcon,
  BuildingIcon,
  FingerprintIcon,
  GitBranchIcon,
  GlobeIcon,
  HistoryIcon,
  InfoIcon,
  KeyRoundIcon,
  LayersIcon,
  LockIcon,
  LogInIcon,
  LogsIcon,
  type LucideIcon,
  MessageSquareIcon,
  MousePointerClickIcon,
  PackageIcon,
  PaletteIcon,
  RadioTowerIcon,
  RefreshCwIcon,
  Settings2,
  ShieldCheckIcon,
  UsersIcon,
  VaultIcon,
  WrenchIcon,
} from "lucide-react"
import { usePathname } from "next/navigation"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { useAuth } from "@/hooks/use-auth"
import { useEntitlements } from "@/hooks/use-entitlements"

/** A page listed in the settings panel of the app sidebar. */
export type SettingsNavItem = {
  title: string
  url: string
  icon: LucideIcon
  isActive?: boolean
  visible?: boolean
  /** Shows a lock; the page itself offers the upgrade. */
  locked?: boolean
  /** Top-level section header rendered above this item (e.g. "Organization"). */
  heading?: string
  /** Nested group header rendered beneath `heading` (e.g. "Custom registry"). */
  subheading?: string
  /** Parent label prepended to the breadcrumb when `title` is scoped to a subgroup. */
  breadcrumbGroup?: string
  items?: {
    title: string
    url: string
    isActive?: boolean
  }[]
}

const ORGANIZATION_HEADING = "Organization"
const PLATFORM_HEADING = "Platform"

/**
 * Organization settings pages the current user can open. Pages other than
 * SCIM and Git providers need `org:update`, which the organization layout
 * enforces, on top of their own read scope.
 */
export function useOrganizationSettingsNav(): SettingsNavItem[] {
  const pathname = usePathname()
  const canAdministerOrg = useScopeCheck("org:update") === true
  const canViewSecretStores = useScopeCheck("org:secret:read") === true
  const canViewSettings = useScopeCheck("org:settings:read") === true
  const canViewVcs = useScopeCheck("org:vcs:read") === true
  const canViewServiceAccounts =
    useScopeCheck("org:service_account:read") === true
  const canViewMembers = useScopeCheck("org:member:read") === true
  const canManageScim = useScopeCheck("org:scim:manage") === true
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements({
    enabled: canAdministerOrg || canManageScim || canViewVcs,
  })
  const entitlementsKnown = hasEntitlementData && !entitlementsLoading
  /** Locks once the plan is known to lack the entitlement. */
  const lacks = (key: Parameters<typeof hasEntitlement>[0]) =>
    entitlementsKnown && !hasEntitlement(key)
  const under = (path: string) => pathname?.startsWith(path) === true
  const settingsVisible = canAdministerOrg && canViewSettings

  const items: SettingsNavItem[] = [
    {
      title: "Members",
      url: "/organization/members",
      icon: UsersIcon,
      isActive: under("/organization/members"),
      visible: canAdministerOrg && canViewMembers,
      subheading: "Access",
    },
    {
      title: "Sessions",
      url: "/organization/sessions",
      icon: LogInIcon,
      isActive: under("/organization/sessions"),
      visible: canAdministerOrg && canViewMembers,
      subheading: "Access",
    },
    {
      title: "Service accounts",
      url: "/organization/settings/service-accounts",
      icon: KeyRoundIcon,
      isActive: under("/organization/settings/service-accounts"),
      visible:
        canAdministerOrg &&
        canViewServiceAccounts &&
        hasEntitlement("service_accounts"),
      subheading: "Access",
    },
    {
      title: "SAML (SSO)",
      url: "/organization/settings/sso",
      icon: LockIcon,
      isActive: under("/organization/settings/sso"),
      visible: settingsVisible,
      subheading: "Access",
    },
    {
      title: "Domains",
      url: "/organization/settings/domains",
      icon: GlobeIcon,
      isActive: under("/organization/settings/domains"),
      visible: settingsVisible,
      subheading: "Access",
    },
    {
      title: "SCIM",
      url: "/organization/settings/scim",
      icon: RefreshCwIcon,
      isActive: under("/organization/settings/scim"),
      visible: canManageScim,
      locked: lacks("rbac_addons"),
      subheading: "Access",
    },
    {
      title: "Application",
      url: "/organization/settings/app",
      icon: Settings2,
      isActive: under("/organization/settings/app"),
      visible: settingsVisible,
      subheading: "General",
    },
    {
      title: "Branding",
      url: "/organization/settings/branding",
      icon: PaletteIcon,
      isActive: under("/organization/settings/branding"),
      visible: settingsVisible,
      locked: lacks("custom_branding"),
      subheading: "General",
    },
    {
      title: "Git providers",
      url: "/organization/vcs",
      icon: GitBranchIcon,
      isActive: under("/organization/vcs"),
      visible: canViewVcs,
      locked: lacks("git_sync"),
      subheading: "General",
    },
    {
      title: "MFA",
      url: "/organization/settings/mfa",
      icon: FingerprintIcon,
      isActive: under("/organization/settings/mfa"),
      visible: settingsVisible,
      subheading: "Security",
    },
    {
      title: "Secret stores",
      url: "/organization/settings/secret-stores",
      icon: VaultIcon,
      isActive: under("/organization/settings/secret-stores"),
      visible: canAdministerOrg && canViewSecretStores,
      locked: lacks("external_secret_stores"),
      subheading: "Security",
    },
    {
      title: "Audit logs",
      url: "/organization/settings/audit",
      icon: LogsIcon,
      isActive: under("/organization/settings/audit"),
      visible: settingsVisible,
      subheading: "Security",
    },
    {
      title: "IP allowlist",
      url: "/organization/settings/security",
      icon: ShieldCheckIcon,
      isActive: under("/organization/settings/security"),
      visible: settingsVisible,
      subheading: "Security",
    },
    {
      title: "Repository",
      url: "/organization/settings/custom-registry",
      icon: BookOpenIcon,
      isActive: pathname === "/organization/settings/custom-registry",
      visible: settingsVisible,
      locked: lacks("custom_registry"),
      subheading: "Custom registry",
      breadcrumbGroup: "Custom registry",
    },
    {
      title: "Versions",
      url: "/organization/settings/custom-registry/versions",
      icon: HistoryIcon,
      isActive: under("/organization/settings/custom-registry/versions"),
      visible: settingsVisible,
      locked: lacks("custom_registry"),
      subheading: "Custom registry",
      breadcrumbGroup: "Custom registry",
    },
    {
      title: "Configuration",
      url: "/organization/settings/agent",
      icon: MousePointerClickIcon,
      isActive: pathname === "/organization/settings/agent",
      visible: settingsVisible,
      subheading: "Agent",
      breadcrumbGroup: "Agent",
    },
    {
      title: "Telemetry",
      url: "/organization/settings/agent/telemetry",
      icon: RadioTowerIcon,
      isActive: under("/organization/settings/agent/telemetry"),
      visible: settingsVisible,
      subheading: "Agent",
      breadcrumbGroup: "Agent",
    },
  ]
  return items.map((item) => ({ ...item, heading: ORGANIZATION_HEADING }))
}

/** Platform admin pages; visible to superusers only. */
export function usePlatformSettingsNav(): SettingsNavItem[] {
  const pathname = usePathname()
  const { user } = useAuth()
  const visible = user?.isSuperuser === true
  const under = (path: string) => pathname?.startsWith(path) === true

  const items: SettingsNavItem[] = [
    {
      title: "Organizations",
      url: "/admin/organizations",
      icon: BuildingIcon,
      isActive: under("/admin/organizations"),
      subheading: "Tenants",
    },
    {
      title: "Users",
      url: "/admin/users",
      icon: UsersIcon,
      isActive: under("/admin/users"),
      subheading: "Tenants",
    },
    {
      title: "Tiers",
      url: "/admin/tiers",
      icon: LayersIcon,
      isActive: under("/admin/tiers"),
      subheading: "Tenants",
    },
    {
      title: "Managed workspaces",
      url: "/admin/managed-package",
      icon: PackageIcon,
      isActive: under("/admin/managed-package"),
      subheading: "Tenants",
    },
    {
      title: "Models",
      url: "/admin/agent",
      icon: MousePointerClickIcon,
      isActive: pathname === "/admin/agent",
      subheading: "Agent",
      breadcrumbGroup: "Agent",
    },
    {
      title: "Slack app",
      url: "/admin/agent/slack",
      icon: MessageSquareIcon,
      isActive: under("/admin/agent/slack"),
      subheading: "Agent",
      breadcrumbGroup: "Agent",
    },
    {
      title: "Security",
      url: "/admin/security",
      icon: ShieldCheckIcon,
      isActive: under("/admin/security"),
      subheading: "Security",
    },
    {
      title: "Audit logs",
      url: "/admin/audit",
      icon: LogsIcon,
      isActive: under("/admin/audit"),
      subheading: "Security",
    },
    {
      title: "Maintenance",
      url: "/admin/maintenance",
      icon: WrenchIcon,
      isActive: under("/admin/maintenance"),
      subheading: "System",
    },
    {
      title: "Build",
      url: "/admin/build-info",
      icon: InfoIcon,
      isActive: under("/admin/build-info"),
      subheading: "System",
    },
    {
      title: "Repositories",
      url: "/admin/registry",
      icon: BookOpenIcon,
      isActive: pathname === "/admin/registry",
      subheading: "Registry",
      breadcrumbGroup: "Registry",
    },
    {
      title: "Versions",
      url: "/admin/registry/versions",
      icon: HistoryIcon,
      isActive: under("/admin/registry/versions"),
      subheading: "Registry",
      breadcrumbGroup: "Registry",
    },
    {
      title: "Settings",
      url: "/admin/registry/settings",
      icon: Settings2,
      isActive: under("/admin/registry/settings"),
      subheading: "Registry",
      breadcrumbGroup: "Registry",
    },
  ]
  return items.map((item) => ({ ...item, visible, heading: PLATFORM_HEADING }))
}
