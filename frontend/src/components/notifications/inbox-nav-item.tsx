"use client"

import { InboxIcon } from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import { useSidebar } from "@/components/ui/sidebar"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useUnreadNotificationCount } from "@/hooks/use-notifications"
import { describeUnreadCount, formatUnreadCount } from "@/lib/notifications"
import { cn } from "@/lib/utils"

/**
 * The icon rail's Inbox entry, above the workspace sections.
 *
 * Shows the unread count across every workspace, polled every 30 seconds.
 */
export function InboxNavItem({
  workspaceId,
  className,
  activeClassName,
}: {
  workspaceId: string
  /** Classes shared with the other rail buttons. */
  className?: string
  /** Classes added while the inbox is the current page. */
  activeClassName?: string
}) {
  const pathname = usePathname()
  const { toggleSidebar, setOpen } = useSidebar()
  const { data: count = 0 } = useUnreadNotificationCount()
  const href = `/workspaces/${workspaceId}/inbox`
  const isActive = pathname === href || pathname?.startsWith(`${href}/`)

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          href={href}
          aria-label="Inbox"
          aria-current={isActive ? "page" : undefined}
          className={cn("relative", className, isActive && activeClassName)}
          onClick={(event) => {
            if (isActive) {
              event.preventDefault()
              toggleSidebar()
            } else {
              setOpen(true)
            }
          }}
        >
          <InboxIcon />
          {count > 0 && (
            <span
              aria-label={describeUnreadCount(count)}
              className="absolute right-0 top-0 flex h-3.5 min-w-3.5 items-center justify-center rounded-full bg-primary px-1 text-[9px] font-semibold leading-none tabular-nums text-primary-foreground"
            >
              {formatUnreadCount(count)}
            </span>
          )}
        </Link>
      </TooltipTrigger>
      <TooltipContent side="right">Inbox</TooltipContent>
    </Tooltip>
  )
}
