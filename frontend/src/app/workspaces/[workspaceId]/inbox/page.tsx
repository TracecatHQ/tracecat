"use client"

import { NotificationInbox } from "@/components/notifications/notification-inbox"
import { SidebarInset } from "@/components/ui/sidebar"

export default function InboxPage() {
  return (
    <SidebarInset className="min-w-0 flex-1 mr-px overflow-hidden">
      <NotificationInbox />
    </SidebarInset>
  )
}
