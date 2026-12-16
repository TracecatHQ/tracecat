"use client"

import { InboxIcon } from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import {
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { useUnreadNotificationCount } from "@/hooks/use-notifications"
import { describeUnreadCount, formatUnreadCount } from "@/lib/notifications"

/**
 * The sidebar's Inbox entry, above the workspace navigation.
 *
 * Shows the unread count across every workspace, polled every 30 seconds.
 */
export function InboxNavItem({ workspaceId }: { workspaceId: string }) {
  const pathname = usePathname()
  const { data: count = 0 } = useUnreadNotificationCount()
  const href = `/workspaces/${workspaceId}/inbox`

  return (
    <SidebarGroup className="pb-0">
      <SidebarGroupContent>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton
              asChild
              isActive={pathname === href}
              className={count > 0 ? "pr-9" : undefined}
            >
              <Link href={href}>
                <InboxIcon />
                <span>Inbox</span>
              </Link>
            </SidebarMenuButton>
            {count > 0 && (
              <SidebarMenuBadge
                aria-label={describeUnreadCount(count)}
                className="bg-violet-500/10 text-violet-700 dark:text-violet-300"
              >
                {formatUnreadCount(count)}
              </SidebarMenuBadge>
            )}
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarGroupContent>
    </SidebarGroup>
  )
}
