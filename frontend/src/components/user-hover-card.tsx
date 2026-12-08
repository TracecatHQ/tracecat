"use client"

import type React from "react"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import type { User } from "@/lib/auth"

/** A user's name and email, shown on hovering ``children``. */
export function UserHoverCard({
  user,
  children,
}: {
  user: User
  children?: React.ReactNode
}) {
  const displayName = user.getDisplayName()
  const avatarText = displayName.substring(0, 1).toUpperCase()

  return (
    <HoverCard>
      <HoverCardTrigger asChild>{children}</HoverCardTrigger>
      <HoverCardContent className="w-auto max-w-xs" side="top">
        <div className="flex items-center gap-3">
          <Avatar className="size-8 shrink-0">
            <AvatarFallback className="text-sm font-medium">
              {avatarText}
            </AvatarFallback>
          </Avatar>
          <div className="flex min-w-0 flex-col">
            <span className="truncate text-sm font-medium">{displayName}</span>
            <span className="truncate text-xs text-muted-foreground">
              {user.email}
            </span>
          </div>
        </div>
      </HoverCardContent>
    </HoverCard>
  )
}
