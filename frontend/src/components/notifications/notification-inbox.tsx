"use client"

import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  ArrowUpRightIcon,
  BellIcon,
  BotIcon,
  InboxIcon,
  MailIcon,
  MailOpenIcon,
  MousePointerClickIcon,
} from "lucide-react"
import { useRouter } from "next/navigation"
import { useMemo } from "react"
import type { NotificationRead } from "@/client"
import {
  useNotificationInboxActions,
  useNotificationInboxState,
} from "@/components/notifications/notification-inbox-context"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { ScrollArea } from "@/components/ui/scroll-area"
import { SidebarTrigger } from "@/components/ui/sidebar"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useNotificationInbox } from "@/hooks/use-notifications"
import { useWorkspaceManager } from "@/lib/hooks"
import { describeSender, isAppLink, senderInitials } from "@/lib/notifications"
import { formatRelative } from "@/lib/time"

/**
 * The detail pane for the selected notification in the inbox. The list and
 * filters live in the sidebar's notifications panel.
 */
export function NotificationInbox() {
  const { filter, workspaceId, selected } = useNotificationInboxState()
  const { update } = useNotificationInboxActions()
  const { workspaces } = useWorkspaceManager()
  const workspaceNames = useMemo(
    () =>
      new Map(
        (workspaces ?? []).map((workspace) => [workspace.id, workspace.name])
      ),
    [workspaces]
  )
  const { data } = useNotificationInbox({ filter, workspaceId })
  const items = data?.pages.flatMap((page) => page.items) ?? []
  // Keep showing the selection after it leaves the current filter (for
  // example once it is read under Unread), using the freshest copy we have.
  const current = items.find((item) => item.id === selected?.id) ?? selected

  return (
    <section className="flex min-h-0 min-w-0 flex-1 flex-col">
      {current ? (
        <NotificationDetail
          item={current}
          workspaceName={workspaceNames.get(current.workspace_id)}
          onToggleRead={() => update(current, { read: !current.read_at })}
          onToggleArchived={() =>
            update(current, { archived: !current.archived_at })
          }
        />
      ) : (
        <>
          <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4 md:hidden">
            <SidebarTrigger className="size-7 shrink-0" />
            <span className="text-sm font-medium">Inbox</span>
          </header>
          <Empty className="min-h-0 flex-1">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <InboxIcon />
              </EmptyMedia>
              <EmptyTitle>No notification selected</EmptyTitle>
              <EmptyDescription>
                Select a notification to see it here.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        </>
      )}
    </section>
  )
}

function SenderAvatar({ item }: { item: NotificationRead }) {
  let content: React.ReactNode
  switch (item.actor_type) {
    case "agent":
      content = <MousePointerClickIcon className="size-3.5" />
      break
    case "service_account":
      content = <BotIcon className="size-3.5" />
      break
    case "user":
      content = senderInitials(item.actor_name ?? "")
      break
    default:
      content = <BellIcon className="size-3.5" />
  }
  return (
    <Avatar className="size-7 shrink-0">
      <AvatarFallback className="text-[11px] font-medium">
        {content}
      </AvatarFallback>
    </Avatar>
  )
}

function NotificationDetail({
  item,
  workspaceName,
  onToggleRead,
  onToggleArchived,
}: {
  item: NotificationRead
  workspaceName: string | undefined
  onToggleRead: () => void
  onToggleArchived: () => void
}) {
  const router = useRouter()
  const link = item.link && isAppLink(item.link) ? item.link : null
  return (
    <div className="flex h-full flex-col">
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-6">
        <SidebarTrigger className="size-7 shrink-0 md:hidden" />
        <h2 className="min-w-0 truncate text-sm font-medium">{item.title}</h2>
        <div className="ml-auto flex items-center gap-1">
          <DetailAction
            label={item.read_at ? "Mark unread" : "Mark read"}
            onClick={onToggleRead}
          >
            {item.read_at ? (
              <MailIcon className="size-4" />
            ) : (
              <MailOpenIcon className="size-4" />
            )}
          </DetailAction>
          <DetailAction
            label={item.archived_at ? "Restore" : "Archive"}
            onClick={onToggleArchived}
          >
            {item.archived_at ? (
              <ArchiveRestoreIcon className="size-4" />
            ) : (
              <ArchiveIcon className="size-4" />
            )}
          </DetailAction>
        </div>
      </header>
      <ScrollArea className="min-h-0 flex-1">
        <article className="mx-auto max-w-2xl space-y-4 px-8 py-6">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <SenderAvatar item={item} />
            <span className="font-medium">{describeSender(item)}</span>
            <span className="text-muted-foreground">
              {[workspaceName, formatRelative(item.created_at)]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </div>
          <h3 className="text-lg font-semibold tracking-tight">{item.title}</h3>
          {item.body && (
            <p className="whitespace-pre-wrap text-sm leading-6">{item.body}</p>
          )}
          {link && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => router.push(link)}
            >
              Open
              <ArrowUpRightIcon className="ml-1.5 size-3.5" />
            </Button>
          )}
        </article>
      </ScrollArea>
    </div>
  )
}

function DetailAction({
  label,
  onClick,
  children,
}: {
  label: string
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          className="size-8"
          aria-label={label}
          onClick={onClick}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  )
}
