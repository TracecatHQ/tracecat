"use client"

import {
  ActivityIcon,
  BlocksIcon,
  BookText,
  BotIcon,
  BoxIcon,
  BracesIcon,
  ClipboardListIcon,
  FileIcon,
  Flag,
  FlagIcon,
  GaugeIcon,
  GitBranchIcon,
  HashIcon,
  InboxIcon,
  KeyRound,
  LayersIcon,
  LibraryIcon,
  ListChecksIcon,
  ListIcon,
  ListVideoIcon,
  LockIcon,
  type LucideIcon,
  MousePointerClickIcon,
  NetworkIcon,
  Pyramid,
  SendIcon,
  Settings,
  Settings2Icon,
  SlidersHorizontalIcon,
  Table2Icon,
  TerminalIcon,
  Timer,
  UsersIcon,
  VariableIcon,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname, useSearchParams } from "next/navigation"
import type * as React from "react"
import { Fragment, useMemo, useState } from "react"
import { useAgentsChannelsHref } from "@/components/agents/external-channels/agents-channels-href"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { LockedFeatureModal } from "@/components/locked-feature-modal"
import { InboxNavItem } from "@/components/notifications/inbox-nav-item"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import { useSettingsModal } from "@/components/settings/settings-modal-context"
import { AppMenu } from "@/components/sidebar/app-menu"
import {
  AppSidebarResizeHandle,
  type AppSidebarWidthMode,
} from "@/components/sidebar/app-sidebar-width"
import {
  ChatSessionsFilterMenu,
  ChatSessionsPanel,
  useChatSessionsPanelState,
} from "@/components/sidebar/chat-sessions-panel"
import {
  NotificationsFilterMenu,
  NotificationsPanel,
} from "@/components/sidebar/notifications-panel"
import {
  type SettingsNavItem,
  useOrganizationSettingsNav,
  usePlatformSettingsNav,
} from "@/components/sidebar/settings-nav"
import {
  TablesFilterMenu,
  TablesPanel,
  useTablesPanelState,
} from "@/components/sidebar/tables-panel"
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
  useSidebar,
} from "@/components/ui/sidebar"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import UserAvatar from "@/components/user-avatar"
import { siteConfig } from "@/config/site"
import { useAuth } from "@/hooks/use-auth"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { VIEW_PARAM } from "@/hooks/use-case-view-state"
import { useCaseViews } from "@/hooks/use-case-views"
import { useContentPack } from "@/hooks/use-content-pack"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useFormsAccess } from "@/hooks/use-forms-access"
import { usePendingApprovalsCount } from "@/hooks/use-pending-approvals-count"
import {
  ALL_SAVED_VIEWS_PARAM,
  SAVED_VIEW_PARAM,
  useSavedViews,
} from "@/hooks/use-saved-views"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { formatPendingApprovalCount } from "@/lib/approvals"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Narrows the sidebar to the icon rail while the active section has no panel.
 * Goes on the `SidebarProvider`, whose inline width it has to override.
 */
export const APP_SIDEBAR_RAIL_ONLY_CLASS =
  "has-[[data-rail-only=true]]:![--sidebar-width:3rem]"

type NavItem = SettingsNavItem & {
  badgeCount?: number
  badgeLabel?: string
  /** Small status pill shown after the title, e.g. "new". */
  tag?: string
}

type NavSection = {
  id: string
  /** Rail tooltip and secondary panel title. */
  title: string
  /** Rail tooltip, when it differs from the panel title. */
  tooltip?: string
  icon: LucideIcon
  items: NavItem[]
  /** Plan-locked: the rail button opens the upgrade dialog. */
  isLocked?: boolean
  /** Entitlements still loading: the rail button is disabled. */
  isPending?: boolean
  /** The panel lists chat sessions instead of the section's pages. */
  listsChatSessions?: boolean
  /** The panel lists workspace tables as a file-viewer accordion. */
  listsTables?: boolean
}

const RAIL_CLASS = "flex h-full w-12 shrink-0 flex-col items-center gap-1 py-2"
const RAIL_WITH_PANEL_CLASS =
  "w-10 pl-2 group-data-[collapsible=icon]:w-12 group-data-[collapsible=icon]:pl-0"
const RAIL_BUTTON_CLASS =
  "relative flex size-8 items-center justify-center rounded-md text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring disabled:pointer-events-none disabled:opacity-50 [&>svg]:size-4"
const RAIL_BUTTON_ACTIVE_CLASS =
  "bg-sidebar-accent text-sidebar-accent-foreground"

function visibleItems(section: NavSection): NavItem[] {
  return section.items.filter((item) => item.visible === true)
}

/** A section with a single plain page has nothing to list in a panel. */
function hasPanel(section: NavSection): boolean {
  if (section.listsChatSessions) {
    return section.isLocked !== true && section.isPending !== true
  }
  if (section.listsTables) {
    return true
  }
  const items = visibleItems(section)
  return items.length > 1 || items.some((item) => item.items !== undefined)
}

function isItemActive(item: NavItem): boolean {
  return (
    item.isActive === true ||
    (item.items?.some((subItem) => subItem.isActive === true) ?? false)
  )
}

/** Icon-only rail entry with its label in a tooltip. */
function RailTooltip({
  label,
  children,
}: {
  label: string
  children: React.ReactNode
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent side="right">{label}</TooltipContent>
    </Tooltip>
  )
}

function RailSectionButton({
  section,
  isActive,
  onLockedSelect,
}: {
  section: NavSection
  isActive: boolean
  onLockedSelect: () => void
}) {
  const { toggleSidebar, setOpen } = useSidebar()
  const label = section.tooltip ?? section.title
  const items = visibleItems(section)
  const badgeCount = items.reduce(
    (total, item) => total + (item.badgeCount ?? 0),
    0
  )
  const className = cn(RAIL_BUTTON_CLASS, isActive && RAIL_BUTTON_ACTIVE_CLASS)
  if (section.isPending) {
    return (
      <button type="button" aria-label={label} className={className} disabled>
        <section.icon />
      </button>
    )
  }
  if (section.isLocked) {
    return (
      <RailTooltip label={label}>
        <button
          type="button"
          aria-label={label}
          className={className}
          onClick={onLockedSelect}
        >
          <section.icon />
          <LockIcon
            aria-hidden="true"
            className="absolute bottom-0.5 right-0.5 !size-2.5"
          />
        </button>
      </RailTooltip>
    )
  }
  return (
    <RailTooltip label={label}>
      <Link
        href={items[0].url}
        aria-label={label}
        aria-current={isActive ? "page" : undefined}
        className={className}
        onClick={(event) => {
          if (!hasPanel(section)) {
            return
          }
          // The active section's icon collapses and restores its panel.
          if (isActive) {
            event.preventDefault()
            toggleSidebar()
          } else {
            setOpen(true)
          }
        }}
      >
        <section.icon />
        {items.every((item) => item.locked === true) ? (
          <>
            <LockIcon
              aria-hidden="true"
              className="absolute bottom-0.5 right-0.5 !size-2.5"
            />
            <span className="sr-only">Requires upgrade</span>
          </>
        ) : null}
        {badgeCount > 0 ? (
          <span
            aria-hidden="true"
            className="absolute right-1 top-1 size-1.5 rounded-full bg-violet-500"
          />
        ) : null}
      </Link>
    </RailTooltip>
  )
}

/** Secondary panel: the pages of the active rail section. */
function SectionPanel({
  section,
  actions,
  children,
}: {
  section: NavSection
  /** Extra header controls, left of the collapse button. */
  actions?: React.ReactNode
  /** Replaces the list of the section's pages. */
  children?: React.ReactNode
}) {
  const items = visibleItems(section)
  // A lone group needs no label when the panel title already names it.
  // Settings always labels its groups (Workspace, Organization, Platform).
  const showHeadings =
    section.id === "settings" ||
    items.some((item) => item.heading === undefined) ||
    new Set(items.map((item) => item.heading)).size > 1
  const hasSubheadings = items.some((item) => item.subheading !== undefined)
  return (
    <div className="flex min-w-0 flex-1 flex-col group-data-[collapsible=icon]:hidden">
      <div className="flex h-12 shrink-0 items-center justify-between pl-4 pr-2">
        <h2 className="truncate text-xs font-medium text-muted-foreground">
          {section.title}
        </h2>
        {actions ? <div className="flex items-center">{actions}</div> : null}
      </div>
      {children ?? (
        <SidebarContent>
          <SidebarGroup className="pt-0">
            <SidebarGroupContent>
              <SidebarMenu>
                {items.map((item, index) => {
                  const prev = items[index - 1]
                  const startsHeading =
                    Boolean(item.heading) &&
                    showHeadings &&
                    prev?.heading !== item.heading
                  const startsSubheading =
                    Boolean(item.subheading) &&
                    (startsHeading || prev?.subheading !== item.subheading)
                  return (
                    <Fragment key={item.url}>
                      {startsHeading ? (
                        <SidebarGroupLabel
                          className={cn(
                            hasSubheadings
                              ? "h-auto py-1 text-xs font-medium text-sidebar-foreground/80"
                              : "mt-2 h-7 text-[11px] font-normal text-muted-foreground",
                            hasSubheadings &&
                              index > 0 &&
                              "mt-3 rounded-none border-t border-sidebar-border/60 pt-3"
                          )}
                        >
                          {item.heading}
                        </SidebarGroupLabel>
                      ) : null}
                      {startsSubheading ? (
                        <SidebarGroupLabel
                          className={cn(
                            "h-6 text-[11px] font-normal text-muted-foreground/75",
                            startsHeading ? "mt-0.5" : "mt-2"
                          )}
                        >
                          {item.subheading}
                        </SidebarGroupLabel>
                      ) : null}
                      <SidebarMenuItem>
                        <SidebarMenuButton
                          asChild
                          isActive={item.isActive}
                          className={cn(
                            "text-xs [&>svg]:size-3.5",
                            item.badgeCount ? "pr-9" : undefined
                          )}
                        >
                          <Link href={item.url}>
                            <item.icon />
                            <span>{item.title}</span>
                            {item.tag ? (
                              <span className="ml-auto shrink-0 rounded-full border px-1.5 py-px text-[10px] font-medium leading-none text-muted-foreground">
                                {item.tag}
                              </span>
                            ) : null}
                          </Link>
                        </SidebarMenuButton>
                        {item.badgeCount ? (
                          <SidebarMenuBadge
                            aria-label={item.badgeLabel}
                            className="bg-violet-500/10 text-violet-700 dark:text-violet-300"
                          >
                            {formatPendingApprovalCount(item.badgeCount)}
                          </SidebarMenuBadge>
                        ) : null}
                        {item.locked ? (
                          <SidebarMenuBadge>
                            <LockIcon aria-hidden="true" className="size-3.5" />
                            <span className="sr-only">Requires upgrade</span>
                          </SidebarMenuBadge>
                        ) : null}
                        {item.items ? (
                          <SidebarMenuSub>
                            {item.items.map((subItem) => (
                              <SidebarMenuSubItem key={subItem.url}>
                                <SidebarMenuSubButton
                                  asChild
                                  isActive={subItem.isActive}
                                  className="text-xs"
                                >
                                  <Link href={subItem.url}>
                                    <span>{subItem.title}</span>
                                  </Link>
                                </SidebarMenuSubButton>
                              </SidebarMenuSubItem>
                            ))}
                          </SidebarMenuSub>
                        ) : null}
                      </SidebarMenuItem>
                    </Fragment>
                  )
                })}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        </SidebarContent>
      )}
    </div>
  )
}

const INBOX_SECTION: NavSection = {
  id: "inbox",
  title: "Notifications",
  icon: InboxIcon,
  items: [],
}

/** The Inbox section's panel: the user's notifications and their filters. */
function InboxSectionPanel() {
  return (
    <SectionPanel section={INBOX_SECTION} actions={<NotificationsFilterMenu />}>
      <NotificationsPanel />
    </SectionPanel>
  )
}

/** The Chat section's panel: the workspace chat sessions and their filters. */
function ChatSectionPanel({
  section,
  basePath,
}: {
  section: NavSection
  basePath: string
}) {
  const { scope, setScope, orderBy, setOrderBy, filters, setFilters } =
    useChatSessionsPanelState()
  return (
    <SectionPanel
      section={section}
      actions={
        <ChatSessionsFilterMenu
          scope={scope}
          onScopeChange={setScope}
          filters={filters}
          onFiltersChange={setFilters}
          orderBy={orderBy}
          onOrderByChange={setOrderBy}
        />
      }
    >
      <ChatSessionsPanel
        basePath={basePath}
        scope={scope}
        filters={filters}
        orderBy={orderBy}
      />
    </SectionPanel>
  )
}

/** The Tables section's panel: workspace tables as a file-viewer accordion. */
function TablesSectionPanel({
  section,
  workspaceId,
  basePath,
}: {
  section: NavSection
  workspaceId: string
  basePath: string
}) {
  const {
    sortField,
    setSortField,
    sortDirection,
    setSortDirection,
    folderFilter,
    setFolderFilter,
  } = useTablesPanelState()
  return (
    <SectionPanel
      section={section}
      actions={
        <TablesFilterMenu
          workspaceId={workspaceId}
          sortField={sortField}
          onSortFieldChange={setSortField}
          sortDirection={sortDirection}
          onSortDirectionChange={setSortDirection}
          folderFilter={folderFilter}
          onFolderFilterChange={setFolderFilter}
        />
      }
    >
      <TablesPanel
        workspaceId={workspaceId}
        basePath={basePath}
        sortField={sortField}
        sortDirection={sortDirection}
        folderFilter={folderFilter}
      />
    </SectionPanel>
  )
}

/**
 * Workspace navigation: an icon rail of sections plus a collapsible secondary
 * panel listing the pages of the section the current route belongs to.
 */
export function AppSidebar({
  showSetup = true,
  ...props
}: React.ComponentProps<typeof Sidebar> & {
  /** Off where the setup dialog is not mounted (outside a workspace route). */
  showSetup?: boolean
}) {
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const ossSetupEnabled = useBuiltinContentPackEnabled()
  const workspaceId = useWorkspaceId()
  const basePath = `/workspaces/${workspaceId}`
  const [lockedFeatureDialogOpen, setLockedFeatureDialogOpen] = useState(false)

  // Scope checks for sidebar items
  const canViewWorkflows = useScopeCheck("workflow:read")
  const canViewAgents = useScopeCheck("agent:read")
  const canExecuteAgents = useScopeCheck("agent:execute")
  const canViewTables = useScopeCheck("table:read")
  const canViewVariables = useScopeCheck("variable:read")
  const canViewSecrets = useScopeCheck("secret:read")
  const canViewIntegrations = useScopeCheck("integration:read")
  const canViewActions = useScopeCheck("org:registry:read")
  const canViewSessions = useScopeCheck("agent:read")
  const canViewMembers = useScopeCheck("workspace:member:read")
  const canViewServiceAccounts = useScopeCheck("workspace:service_account:read")
  const canViewMcpAccess = useScopeCheck("workspace:read")
  const canViewCases = useScopeCheck("case:read")
  const canViewKnowledge = useScopeCheck("knowledge:read")
  // The builder pages need one of these on top of `form:read`; a requester
  // who can only fill in forms has no use for the list.
  const canReadForms = useScopeCheck("form:read")
  const canBuildForms = useScopeCheck(undefined, [
    "form:update",
    "form:submission:read",
  ])
  // Without the entitlement the link stays and the page explains why Forms is
  // unavailable.
  const formsAccess = useFormsAccess()
  const formsVisible = formsAccess !== "loading"
  const canViewTunnels = useScopeCheck("tunnel:read")
  const canUpdateWorkspace = useScopeCheck("workspace:update")
  const canViewTriggers = useScopeCheck("trigger:read")
  const channelsHref = useAgentsChannelsHref(workspaceId)
  const canConfigureSetup = useScopeCheck(undefined, [
    "agent:update",
    "secret:create",
    "variable:create",
  ])
  // Sync users push/pull; Git sync managers read or configure the connection.
  const canOpenGitSync = useScopeCheck(undefined, [
    "workspace_sync:push",
    "workspace_sync:pull",
    "workspace_sync:read",
    "workspace_sync:update",
    "workspace_sync:delete",
  ])
  const canAccessMissionControl =
    canExecuteAgents === true && canViewAgents === true
  const shouldLoadEntitlements =
    canViewAgents === true ||
    canExecuteAgents === true ||
    canViewServiceAccounts === true ||
    canViewSessions === true ||
    canOpenGitSync === true ||
    canViewCases === true
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsIsLoading,
  } = useEntitlements({
    enabled: shouldLoadEntitlements,
  })
  const entitlementsKnown = !entitlementsIsLoading && hasEntitlementData
  const workspaceChatEnabled = hasEntitlement("workspace_chat")
  const serviceAccountsEnabled = hasEntitlement("service_accounts")
  const gitSyncEnabled = hasEntitlement("git_sync")
  // Open to every plan; the tab checks each trigger kind's entitlement itself.
  const triggersVisible = canViewTriggers === true
  const { workspace } = useWorkspaceDetails({ enabled: Boolean(workspaceId) })
  const resolveSidebarViewId = (
    onPage: boolean,
    paramName: string,
    defaultViewId: string | null | undefined
  ) => {
    if (!onPage) return null
    const param = searchParams?.get(paramName) ?? null
    if (param === ALL_SAVED_VIEWS_PARAM) return null
    return param ?? defaultViewId ?? null
  }
  // Case views are an enterprise feature (case add-ons).
  const caseViews = useCaseViews(
    workspaceId,
    canViewCases === true && hasEntitlement("case_addons")
  )
  const activeCaseViewId = resolveSidebarViewId(
    Boolean(pathname?.startsWith(`${basePath}/cases`)),
    VIEW_PARAM,
    hasEntitlement("case_addons")
      ? workspace?.settings?.default_case_view_id
      : null
  )
  // Only pinned views appear under Cases, built-in ones included.
  const caseViewItems = useMemo(
    () =>
      caseViews.pinned.map((view) => ({
        title: view.name,
        url: `${basePath}/cases?${new URLSearchParams({ [VIEW_PARAM]: view.id })}`,
        isActive: activeCaseViewId === view.id,
      })),
    [caseViews.pinned, basePath, activeCaseViewId]
  )
  // Pinned session and run views. The built-in session view needs no
  // entitlement; saved views load only with custom views.
  const sessionViews = useSavedViews(
    "sessions",
    workspaceId,
    canViewSessions === true
  )
  const runViews = useSavedViews("runs", workspaceId, canViewWorkflows === true)
  const activeSessionViewId = resolveSidebarViewId(
    Boolean(pathname?.startsWith(`${basePath}/sessions`)),
    SAVED_VIEW_PARAM,
    workspace?.settings?.default_session_view_id
  )
  const activeRunViewId = resolveSidebarViewId(
    Boolean(pathname?.startsWith(`${basePath}/runs`)),
    SAVED_VIEW_PARAM,
    workspace?.settings?.default_run_view_id
  )
  const sessionViewItems = useMemo(
    () =>
      sessionViews.pinned.map((view) => ({
        title: view.name,
        url: `${basePath}/sessions?${new URLSearchParams({ [SAVED_VIEW_PARAM]: view.id })}`,
        isActive: activeSessionViewId === view.id,
      })),
    [sessionViews.pinned, basePath, activeSessionViewId]
  )
  const runViewItems = useMemo(
    () =>
      runViews.pinned.map((view) => ({
        title: view.name,
        url: `${basePath}/runs?${new URLSearchParams({ [SAVED_VIEW_PARAM]: view.id })}`,
        isActive: activeRunViewId === view.id,
      })),
    [runViews.pinned, basePath, activeRunViewId]
  )
  const { data: pendingApprovalsCount = 0 } = usePendingApprovalsCount(
    workspaceId,
    {
      enabled: canViewSessions === true,
    }
  )

  const organizationSettingsNav = useOrganizationSettingsNav()
  const platformSettingsNav = usePlatformSettingsNav()
  const under = (path: string) => pathname?.startsWith(`${basePath}${path}`)
  const casesSettingsPaths = [
    "/cases/custom-fields",
    "/cases/dropdowns",
    "/cases/closure-requirements",
    "/cases/durations",
    "/cases/triage",
    "/cases/knowledge",
  ]
  const chatLocked = entitlementsKnown && !workspaceChatEnabled

  const sections: NavSection[] = [
    {
      id: "chat",
      title: "Chat",
      icon: SendIcon,
      isLocked: chatLocked,
      isPending: !entitlementsKnown,
      listsChatSessions: true,
      items: [
        {
          title: "Chat",
          url: `${basePath}/chat`,
          icon: SendIcon,
          isActive: under("/chat"),
          visible: canAccessMissionControl,
        },
      ],
    },
    {
      id: "cases",
      title: "Cases",
      icon: LayersIcon,
      items: [
        {
          title: "Cases",
          url: `${basePath}/cases`,
          icon: LayersIcon,
          // Stay highlighted unless a listed view is the active one, so an
          // unknown or deleted ?view= still marks Cases as the current page.
          isActive:
            under("/cases") &&
            !casesSettingsPaths.some((path) => under(path)) &&
            !caseViewItems.some((item) => item.isActive),
          visible: canViewCases === true,
          items: caseViewItems.length > 0 ? caseViewItems : undefined,
        },
        {
          title: "Evals",
          url: `${basePath}/evals`,
          icon: GaugeIcon,
          isActive: under("/evals"),
          visible: canViewCases === true,
        },
        {
          title: "Knowledge",
          url: `${basePath}/cases/knowledge`,
          icon: LibraryIcon,
          isActive: under("/cases/knowledge"),
          visible: canViewCases === true && canViewKnowledge === true,
        },
        {
          title: "Fields",
          url: `${basePath}/cases/custom-fields`,
          icon: BracesIcon,
          isActive: under("/cases/custom-fields"),
          visible: canViewCases === true,
          heading: "Settings",
        },
        {
          title: "Dropdowns",
          url: `${basePath}/cases/dropdowns`,
          icon: ListIcon,
          isActive: under("/cases/dropdowns"),
          visible: canViewCases === true,
          heading: "Settings",
        },
        {
          title: "Closure",
          url: `${basePath}/cases/closure-requirements`,
          icon: Flag,
          isActive: under("/cases/closure-requirements"),
          visible: canViewCases === true,
          heading: "Settings",
        },
        {
          title: "Durations",
          url: `${basePath}/cases/durations`,
          icon: Timer,
          isActive: under("/cases/durations"),
          visible: canViewCases === true,
          heading: "Settings",
        },
        {
          title: "Triage",
          url: `${basePath}/cases/triage`,
          icon: MousePointerClickIcon,
          isActive: under("/cases/triage"),
          visible: canViewCases === true,
          heading: "Settings",
        },
      ],
    },
    {
      id: "monitor",
      title: "Monitor",
      icon: ActivityIcon,
      items: [
        {
          title: "Runs",
          url: `${basePath}/runs`,
          icon: ListVideoIcon,
          isActive:
            under("/runs") && !runViewItems.some((item) => item.isActive),
          visible: canViewWorkflows === true,
          items: runViewItems.length > 0 ? runViewItems : undefined,
        },
        {
          title: "Sessions",
          url: `${basePath}/sessions`,
          icon: ListChecksIcon,
          isActive:
            under("/sessions") &&
            !sessionViewItems.some((item) => item.isActive),
          visible: canViewSessions === true,
          items: sessionViewItems.length > 0 ? sessionViewItems : undefined,
          badgeCount: pendingApprovalsCount,
          badgeLabel: `${pendingApprovalsCount} pending approval${pendingApprovalsCount === 1 ? "" : "s"}`,
        },
        {
          title: "Response",
          url: `${basePath}/response-runs`,
          icon: ListVideoIcon,
          isActive: under("/response-runs"),
          visible: canViewWorkflows === true,
        },
      ],
    },
    {
      id: "automate",
      title: "Automate",
      icon: WorkflowIcon,
      items: [
        {
          title: "Workflows",
          url: `${basePath}/workflows`,
          icon: WorkflowIcon,
          isActive: under("/workflows"),
          visible: canViewWorkflows === true,
        },
        {
          title: "Forms",
          url: `${basePath}/forms`,
          icon: ClipboardListIcon,
          isActive: under("/forms"),
          visible:
            formsVisible && canReadForms === true && canBuildForms === true,
        },
        {
          title: "Triggers",
          url: `${basePath}/triggers`,
          icon: ZapIcon,
          isActive: under("/triggers"),
          visible: triggersVisible,
        },
        {
          title: "Response",
          url: `${basePath}/response-actions`,
          icon: ListChecksIcon,
          isActive: under("/response-actions"),
          visible: canViewCases === true,
        },
      ],
    },
    {
      id: "agents",
      title: "Agents",
      icon: MousePointerClickIcon,
      items: [
        {
          title: "Agents",
          url: `${basePath}/agents`,
          icon: MousePointerClickIcon,
          isActive: under("/agents") && !under("/agents/channels"),
          visible: canViewAgents === true,
        },
        {
          title: "Skills",
          url: `${basePath}/skills`,
          icon: Pyramid,
          isActive: under("/skills"),
          visible: canViewAgents === true,
        },
        {
          title: "Library",
          url: `${basePath}/library`,
          icon: LibraryIcon,
          isActive: under("/library"),
          visible: canViewAgents === true && ossSetupEnabled,
          tag: "new",
        },
        {
          title: "Channels",
          url: channelsHref ?? `${basePath}/agents/channels`,
          icon: HashIcon,
          isActive: under("/agents/channels"),
          visible: canViewAgents === true && channelsHref !== undefined,
        },
      ],
    },
    {
      id: "tables",
      title: "Tables",
      icon: Table2Icon,
      listsTables: true,
      items: [
        {
          title: "Tables",
          url: `${basePath}/tables`,
          icon: Table2Icon,
          isActive: under("/tables"),
          visible: canViewTables === true,
        },
      ],
    },
    {
      id: "configure",
      title: "Configure",
      icon: BlocksIcon,
      items: [
        {
          title: "Variables",
          url: `${basePath}/variables`,
          icon: VariableIcon,
          isActive: under("/variables"),
          visible: canViewVariables === true,
        },
        {
          title: "Secrets",
          url: `${basePath}/secrets`,
          icon: KeyRound,
          isActive: under("/secrets"),
          visible: canViewSecrets === true,
        },
        {
          title: "Integrations",
          url: `${basePath}/integrations`,
          icon: BlocksIcon,
          isActive: under("/integrations"),
          visible: canViewIntegrations === true || canViewSecrets === true,
        },
        {
          title: "Actions",
          url: `${basePath}/actions`,
          icon: BoxIcon,
          isActive: under("/actions"),
          visible: canViewActions === true,
        },
      ],
    },
    {
      id: "git-sync",
      title: "Git sync",
      icon: GitBranchIcon,
      items: [
        {
          title: "Git sync",
          url: `${basePath}/git-sync`,
          icon: GitBranchIcon,
          isActive: under("/git-sync"),
          visible: canOpenGitSync === true,
          // Stays visible without the entitlement so the page can offer the upgrade.
          locked: entitlementsKnown && !gitSyncEnabled,
        },
      ],
    },
  ]

  const settingsSection: NavSection = {
    id: "settings",
    title: "Settings",
    icon: Settings,
    items: [
      {
        title: "Members",
        url: `${basePath}/members`,
        icon: UsersIcon,
        isActive: under("/members"),
        visible: canViewMembers === true,
        heading: "Workspace",
        subheading: "Access",
      },
      {
        title: "Service accounts",
        url: `${basePath}/service-accounts`,
        icon: BotIcon,
        isActive: under("/service-accounts"),
        visible: canViewServiceAccounts === true && serviceAccountsEnabled,
        heading: "Workspace",
        subheading: "Access",
      },
      {
        title: "MCP access",
        url: `${basePath}/mcp`,
        icon: TerminalIcon,
        isActive:
          pathname === `${basePath}/mcp` ||
          pathname?.startsWith(`${basePath}/mcp/`),
        visible: canViewMcpAccess === true,
        heading: "Workspace",
        subheading: "Access",
      },
      {
        title: "Details",
        url: `${basePath}/general`,
        icon: Settings2Icon,
        isActive: pathname === `${basePath}/general`,
        visible: canUpdateWorkspace === true,
        heading: "Workspace",
        subheading: "General",
      },
      {
        title: "Workflows",
        url: `${basePath}/general/workflows`,
        icon: WorkflowIcon,
        isActive: under("/general/workflows"),
        visible: canUpdateWorkspace === true,
        heading: "Workspace",
        subheading: "General",
      },
      {
        title: "Cases",
        url: `${basePath}/general/cases`,
        icon: LayersIcon,
        isActive: under("/general/cases"),
        visible: canUpdateWorkspace === true,
        heading: "Workspace",
        subheading: "General",
      },
      {
        title: "Views",
        url: `${basePath}/general/views`,
        icon: SlidersHorizontalIcon,
        isActive: under("/general/views"),
        visible: canUpdateWorkspace === true,
        heading: "Workspace",
        subheading: "General",
      },
      {
        title: "Files",
        url: `${basePath}/general/files`,
        icon: FileIcon,
        isActive: under("/general/files"),
        visible: canUpdateWorkspace === true,
        heading: "Workspace",
        subheading: "General",
      },
      {
        title: "Tunnels",
        url: `${basePath}/tunnels`,
        icon: NetworkIcon,
        isActive: under("/tunnels"),
        visible: canViewTunnels === true,
        heading: "Workspace",
        subheading: "General",
      },
      ...organizationSettingsNav,
      ...platformSettingsNav,
    ],
  }

  const railSections = sections.filter(
    (section) => visibleItems(section).length > 0
  )
  const showSettings = visibleItems(settingsSection).length > 0
  const allSections = showSettings
    ? [...railSections, settingsSection]
    : railSections
  // The panel follows the route; a locked or loading section has no pages.
  // The inbox has its own notifications panel in the sidebar.
  // Organization and platform pages with no item of their own (such as
  // access control) still belong to Settings.
  const isSettingsRoute =
    pathname?.startsWith("/organization") === true ||
    pathname?.startsWith("/admin") === true
  const isInboxRoute = under("/inbox") === true
  const activeSection = isInboxRoute
    ? undefined
    : (allSections.find((section) =>
        visibleItems(section).some(isItemActive)
      ) ??
      (isSettingsRoute && showSettings ? settingsSection : undefined) ??
      allSections.find((section) => !section.isLocked && !section.isPending))
  const showPanel =
    isInboxRoute || (activeSection !== undefined && hasPanel(activeSection))
  const appSidebarWidthMode: AppSidebarWidthMode =
    isInboxRoute ||
    activeSection?.listsChatSessions ||
    activeSection?.listsTables
      ? "list"
      : "pages"

  return (
    <Sidebar
      collapsible="icon"
      variant="inset"
      data-rail-only={!showPanel}
      {...props}
    >
      <LockedFeatureModal
        open={lockedFeatureDialogOpen}
        onOpenChange={setLockedFeatureDialogOpen}
      />
      <div className="flex size-full min-h-0 flex-row">
        <nav
          aria-label="Sections"
          className={cn(RAIL_CLASS, showPanel && RAIL_WITH_PANEL_CLASS)}
        >
          <AppMenu workspaceId={workspaceId} />
          <div className="mt-1 flex min-h-0 flex-1 flex-col items-center gap-1 overflow-y-auto no-scrollbar">
            <InboxNavItem
              workspaceId={workspaceId}
              className={RAIL_BUTTON_CLASS}
              activeClassName={RAIL_BUTTON_ACTIVE_CLASS}
            />
            {railSections.map((section) => (
              <RailSectionButton
                key={section.id}
                section={section}
                isActive={section.id === activeSection?.id}
                onLockedSelect={() => setLockedFeatureDialogOpen(true)}
              />
            ))}
          </div>
          <div className="flex flex-col items-center gap-1">
            {showSetup &&
              canViewAgents === true &&
              canConfigureSetup === true &&
              ossSetupEnabled && (
                <SetupTracecatEntry workspaceId={workspaceId} />
              )}
            <RailTooltip label="Docs">
              <Link
                href={siteConfig.links.docs}
                target="_blank"
                rel="noopener noreferrer"
                aria-label="Docs"
                className={RAIL_BUTTON_CLASS}
              >
                <BookText />
              </Link>
            </RailTooltip>
            {showSettings && (
              <RailSectionButton
                section={settingsSection}
                isActive={settingsSection.id === activeSection?.id}
                onLockedSelect={() => setLockedFeatureDialogOpen(true)}
              />
            )}
            <UserRailButton />
          </div>
        </nav>
        {isInboxRoute ? <InboxSectionPanel /> : null}
        {activeSection && showPanel && activeSection.listsChatSessions ? (
          <ChatSectionPanel section={activeSection} basePath={basePath} />
        ) : null}
        {activeSection && showPanel && activeSection.listsTables ? (
          <TablesSectionPanel
            section={activeSection}
            workspaceId={workspaceId}
            basePath={basePath}
          />
        ) : null}
        {activeSection &&
        showPanel &&
        !activeSection.listsChatSessions &&
        !activeSection.listsTables ? (
          <SectionPanel section={activeSection} />
        ) : null}
      </div>
      {showPanel ? <AppSidebarResizeHandle mode={appSidebarWidthMode} /> : null}
    </Sidebar>
  )
}

/**
 * The app sidebar for a user who belongs to no workspace: the same icon rail
 * and Settings panel, listing the organization and platform pages they can
 * open.
 */
export function SettingsSidebar(props: React.ComponentProps<typeof Sidebar>) {
  const { toggleSidebar } = useSidebar()
  const organizationSettingsNav = useOrganizationSettingsNav()
  const platformSettingsNav = usePlatformSettingsNav()
  const section: NavSection = {
    id: "settings",
    title: "Settings",
    icon: Settings,
    items: [...organizationSettingsNav, ...platformSettingsNav],
  }
  const showPanel = visibleItems(section).length > 0
  return (
    <Sidebar
      collapsible="icon"
      variant="inset"
      data-rail-only={!showPanel}
      {...props}
    >
      <div className="flex size-full min-h-0 flex-row">
        <nav
          aria-label="Sections"
          className={cn(RAIL_CLASS, showPanel && RAIL_WITH_PANEL_CLASS)}
        >
          <Link
            href="/workspaces"
            aria-label="Tracecat"
            className="flex size-8 items-center justify-center rounded-md outline-none transition-colors hover:bg-sidebar-accent focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring"
          >
            <img src="/icon.png" alt="Tracecat" className="size-6" />
          </Link>
          <div className="flex-1" />
          <div className="flex flex-col items-center gap-1">
            <RailTooltip label="Docs">
              <Link
                href={siteConfig.links.docs}
                target="_blank"
                rel="noopener noreferrer"
                aria-label="Docs"
                className={RAIL_BUTTON_CLASS}
              >
                <BookText />
              </Link>
            </RailTooltip>
            {showPanel ? (
              <RailTooltip label="Settings">
                <button
                  type="button"
                  aria-label="Settings"
                  className={cn(RAIL_BUTTON_CLASS, RAIL_BUTTON_ACTIVE_CLASS)}
                  onClick={toggleSidebar}
                >
                  <Settings />
                </button>
              </RailTooltip>
            ) : null}
            <UserRailButton />
          </div>
        </nav>
        {showPanel ? <SectionPanel section={section} /> : null}
      </div>
      {showPanel ? <AppSidebarResizeHandle /> : null}
    </Sidebar>
  )
}

/** The signed-in user's avatar; opens the account settings dialog. */
function UserRailButton() {
  const { user } = useAuth()
  const { setOpen } = useSettingsModal()
  return (
    <RailTooltip label="Account settings">
      <button
        type="button"
        aria-label="Account settings"
        className={RAIL_BUTTON_CLASS}
        onClick={() => setOpen(true)}
      >
        {user ? (
          <UserAvatar
            email={user.email}
            firstName={user.firstName}
            className="size-6"
            fallbackClassName="text-xs"
          />
        ) : (
          <SlidersHorizontalIcon />
        )}
      </button>
    </RailTooltip>
  )
}

/** The rail's "Getting started" entry: opens the setup dialog. */
function SetupTracecatEntry({ workspaceId }: { workspaceId: string }) {
  const { contentPack: bundle } = useContentPack(workspaceId)
  const { open } = useSetupTracecat()
  if (!bundle) return null
  const connected = bundle.connections.filter(
    (c) => c.status === "connected"
  ).length
  const label = `Getting started (${connected}/${bundle.connections.length})`
  return (
    <RailTooltip label={label}>
      <button
        type="button"
        aria-label={label}
        className={RAIL_BUTTON_CLASS}
        onClick={() => open(bundle.model.ready ? "tools" : "model")}
      >
        <FlagIcon />
      </button>
    </RailTooltip>
  )
}
