"use client"

import {
  BookOpenIcon,
  BuildingIcon,
  InfoIcon,
  LayersIcon,
  LogOutIcon,
  LogsIcon,
  MousePointerClickIcon,
  PackageIcon,
  ShieldCheckIcon,
  UsersIcon,
  WrenchIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import type * as React from "react"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
  SidebarRail,
} from "@/components/ui/sidebar"
import { useAuthActions } from "@/hooks/use-auth"
import {
  formatDocumentTitle,
  useDocumentTitle,
} from "@/hooks/use-document-title"

export function AdminSidebar({
  ...props
}: React.ComponentProps<typeof Sidebar>) {
  const pathname = usePathname()
  const { logout } = useAuthActions()
  const handleLogout = async () => {
    await logout()
  }

  const navPlatformBeforeAgent = [
    {
      title: "Organizations",
      url: "/admin/organizations",
      icon: BuildingIcon,
      isActive: pathname?.includes("/admin/organizations"),
    },
    {
      title: "Users",
      url: "/admin/users",
      icon: UsersIcon,
      isActive: pathname?.includes("/admin/users"),
    },
    {
      title: "Tiers",
      url: "/admin/tiers",
      icon: LayersIcon,
      isActive: pathname?.includes("/admin/tiers"),
    },
  ]

  const navPlatformAfterAgent = [
    {
      title: "Managed Workspaces",
      url: "/admin/managed-package",
      icon: PackageIcon,
      isActive: pathname?.includes("/admin/managed-package"),
    },
    {
      title: "Audit Logs",
      url: "/admin/audit",
      icon: LogsIcon,
      isActive: pathname?.includes("/admin/audit"),
    },
    {
      title: "Security",
      url: "/admin/security",
      icon: ShieldCheckIcon,
      isActive: pathname?.includes("/admin/security"),
    },
    {
      title: "Maintenance",
      url: "/admin/maintenance",
      icon: WrenchIcon,
      isActive: pathname?.includes("/admin/maintenance"),
    },
    {
      title: "Build",
      url: "/admin/build-info",
      icon: InfoIcon,
      isActive: pathname?.includes("/admin/build-info"),
    },
  ]

  const navAgent = [
    {
      title: "Models",
      url: "/admin/agent",
      isActive: pathname === "/admin/agent",
    },
    {
      title: "Slack App",
      url: "/admin/agent/slack",
      isActive: pathname?.includes("/admin/agent/slack"),
    },
  ]

  const navRegistry = [
    {
      title: "Repositories",
      url: "/admin/registry",
      isActive: pathname === "/admin/registry",
    },
    {
      title: "Versions",
      url: "/admin/registry/versions",
      isActive: pathname?.includes("/admin/registry/versions"),
    },
    {
      title: "Settings",
      url: "/admin/registry/settings",
      isActive: pathname?.includes("/admin/registry/settings"),
    },
  ]

  const activeNavItem = [
    ...navPlatformBeforeAgent,
    ...navPlatformAfterAgent,
    ...navAgent,
    ...navRegistry,
  ].find((item) => item.isActive)
  useDocumentTitle(formatDocumentTitle("Admin", activeNavItem?.title))

  function renderNavItem(item: (typeof navPlatformAfterAgent)[number]) {
    return (
      <SidebarMenuItem key={item.title}>
        <SidebarMenuButton asChild isActive={item.isActive}>
          <Link href={item.url}>
            <item.icon />
            <span>{item.title}</span>
          </Link>
        </SidebarMenuButton>
      </SidebarMenuItem>
    )
  }

  return (
    <Sidebar collapsible="offcanvas" variant="inset" {...props}>
      <SidebarContent>
        <SidebarGroup>
          <SidebarGroupLabel>Platform</SidebarGroupLabel>
          <SidebarGroupContent>
            <SidebarMenu>
              {navPlatformBeforeAgent.map(renderNavItem)}
              <SidebarMenuItem>
                <div className="flex w-full items-center gap-2 overflow-hidden rounded-md py-1.5 px-2 text-left text-[13px] text-sidebar-foreground">
                  <MousePointerClickIcon className="size-4 shrink-0" />
                  <span className="font-medium">Agent</span>
                </div>
                <SidebarMenuSub>
                  {navAgent.map((subItem) => (
                    <SidebarMenuSubItem key={subItem.title}>
                      <SidebarMenuSubButton
                        asChild
                        isActive={subItem.isActive}
                        className="text-[13px]"
                      >
                        <Link href={subItem.url}>
                          <span>{subItem.title}</span>
                        </Link>
                      </SidebarMenuSubButton>
                    </SidebarMenuSubItem>
                  ))}
                </SidebarMenuSub>
              </SidebarMenuItem>
              {navPlatformAfterAgent.map(renderNavItem)}
              <SidebarMenuItem>
                <div className="flex w-full items-center gap-2 overflow-hidden rounded-md py-1.5 px-2 text-left text-[13px] text-sidebar-foreground">
                  <BookOpenIcon className="size-4 shrink-0" />
                  <span className="font-medium">Registry</span>
                </div>
                <SidebarMenuSub>
                  {navRegistry.map((subItem) => (
                    <SidebarMenuSubItem key={subItem.title}>
                      <SidebarMenuSubButton
                        asChild
                        isActive={subItem.isActive}
                        className="text-[13px]"
                      >
                        <Link href={subItem.url}>
                          <span>{subItem.title}</span>
                        </Link>
                      </SidebarMenuSubButton>
                    </SidebarMenuSubItem>
                  ))}
                </SidebarMenuSub>
              </SidebarMenuItem>
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarContent>
      <SidebarFooter>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton onClick={handleLogout} tooltip="Logout">
              <LogOutIcon />
              <span>Logout</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarFooter>
      <SidebarRail />
    </Sidebar>
  )
}
