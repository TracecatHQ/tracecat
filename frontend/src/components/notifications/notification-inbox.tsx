"use client"

import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  ArrowUpRightIcon,
  BellIcon,
  BotIcon,
  CheckCheckIcon,
  InboxIcon,
  MailIcon,
  MailOpenIcon,
  MoreHorizontalIcon,
  MousePointerClickIcon,
} from "lucide-react"
import { useRouter } from "next/navigation"
import { useMemo, useState } from "react"
import type { NotificationRead, NotificationUpdate } from "@/client"
import { compactTimeAgo } from "@/components/timestamps"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { ToggleTabs } from "@/components/ui/toggle-tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  type InboxFilter,
  useMarkAllNotificationsRead,
  useNotificationInbox,
  useUpdateNotification,
} from "@/hooks/use-notifications"
import { useWorkspaceManager } from "@/lib/hooks"
import { describeSender, isAppLink, senderInitials } from "@/lib/notifications"
import { formatRelative } from "@/lib/time"
import { cn } from "@/lib/utils"

const ALL_WORKSPACES = "all"

const FILTER_OPTIONS: { value: InboxFilter; content: string }[] = [
  { value: "all", content: "Inbox" },
  { value: "unread", content: "Unread" },
  { value: "archived", content: "Archived" },
]

/**
 * The requesting user's notifications from every workspace they belong to:
 * a list on the left and the selected notification on the right.
 */
export function NotificationInbox() {
  const [filter, setFilter] = useState<InboxFilter>("all")
  const [workspaceFilter, setWorkspaceFilter] = useState(ALL_WORKSPACES)
  const [selected, setSelected] = useState<NotificationRead | null>(null)
  const workspaceId =
    workspaceFilter === ALL_WORKSPACES ? undefined : workspaceFilter
  const { workspaces } = useWorkspaceManager()
  const workspaceNames = useMemo(
    () =>
      new Map(
        (workspaces ?? []).map((workspace) => [workspace.id, workspace.name])
      ),
    [workspaces]
  )
  const { data, isLoading, hasNextPage, fetchNextPage, isFetchingNextPage } =
    useNotificationInbox({ filter, workspaceId })
  const { mutate: updateNotification } = useUpdateNotification()
  const { mutate: markAllRead, isPending: markingAllRead } =
    useMarkAllNotificationsRead()
  const items = data?.pages.flatMap((page) => page.items) ?? []
  // Keep showing the selection after it leaves the current filter (for
  // example once it is read under Unread), using the freshest copy we have.
  const current = items.find((item) => item.id === selected?.id) ?? selected

  function update(item: NotificationRead, change: NotificationUpdate) {
    updateNotification(
      { notificationId: item.id, update: change },
      {
        // The user may have picked another item or changed the filter while
        // this was in flight: refresh the selection only if it is unchanged.
        onSuccess: (updated) =>
          setSelected((prev) => (prev?.id === updated.id ? updated : prev)),
      }
    )
  }

  function select(item: NotificationRead) {
    setSelected(item)
    if (!item.read_at) {
      update(item, { read: true })
    }
  }

  return (
    <div className="flex min-h-0 w-full flex-1">
      <section className="flex w-[380px] shrink-0 flex-col border-r">
        <header className="flex h-12 shrink-0 items-center gap-2 px-4">
          <h1 className="text-sm font-medium">Inbox</h1>
          <div className="ml-auto flex items-center gap-1">
            <Select
              value={workspaceFilter}
              onValueChange={(value) => {
                setWorkspaceFilter(value)
                setSelected(null)
              }}
            >
              <SelectTrigger className="h-7 w-[150px] text-xs">
                <SelectValue placeholder="All workspaces" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL_WORKSPACES}>All workspaces</SelectItem>
                {(workspaces ?? []).map((workspace) => (
                  <SelectItem key={workspace.id} value={workspace.id}>
                    {workspace.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7"
                  aria-label="Inbox actions"
                >
                  <MoreHorizontalIcon className="size-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem
                  disabled={markingAllRead || filter === "archived"}
                  onSelect={() => markAllRead(workspaceId)}
                >
                  <CheckCheckIcon className="mr-2 size-4" />
                  Mark all read
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </header>
        <div className="px-4 pb-2">
          <ToggleTabs<InboxFilter>
            size="sm"
            value={filter}
            onValueChange={(value) => {
              setFilter(value)
              setSelected(null)
            }}
            options={FILTER_OPTIONS}
          />
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto">
          {!isLoading && items.length === 0 ? (
            <Empty className="py-12">
              <EmptyHeader>
                <EmptyTitle>No notifications</EmptyTitle>
                <EmptyDescription>
                  {filter === "archived"
                    ? "Archived notifications appear here."
                    : "You're all caught up."}
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          ) : (
            <ul className="flex flex-col gap-0.5 px-2 pb-2">
              {items.map((item) => (
                <RowMenuTarget key={item.id}>
                  <li className="group relative">
                    <NotificationRow
                      item={item}
                      isSelected={item.id === current?.id}
                      onSelect={() => select(item)}
                    />
                    <div className="absolute inset-y-0 right-1 flex items-center">
                      <RowMenu>
                        <RowMenuButton
                          label="Notification actions"
                          className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100"
                        />
                        <RowMenuContent>
                          <RowMenuItem
                            onSelect={() =>
                              update(item, { read: !item.read_at })
                            }
                          >
                            {item.read_at ? <MailIcon /> : <MailOpenIcon />}
                            {item.read_at ? "Mark unread" : "Mark read"}
                          </RowMenuItem>
                          <RowMenuItem
                            onSelect={() =>
                              update(item, { archived: !item.archived_at })
                            }
                          >
                            {item.archived_at ? (
                              <ArchiveRestoreIcon />
                            ) : (
                              <ArchiveIcon />
                            )}
                            {item.archived_at ? "Restore" : "Archive"}
                          </RowMenuItem>
                        </RowMenuContent>
                      </RowMenu>
                    </div>
                  </li>
                </RowMenuTarget>
              ))}
            </ul>
          )}
          {hasNextPage && (
            <div className="flex justify-center pb-3">
              <Button
                size="sm"
                variant="ghost"
                disabled={isFetchingNextPage}
                onClick={() => fetchNextPage()}
              >
                Load more
              </Button>
            </div>
          )}
        </div>
      </section>
      <section className="min-w-0 flex-1">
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
          <Empty className="h-full">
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
        )}
      </section>
    </div>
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

function NotificationRow({
  item,
  isSelected,
  onSelect,
}: {
  item: NotificationRead
  isSelected: boolean
  onSelect: () => void
}) {
  const unread = !item.read_at
  const sender = describeSender(item)
  const preview = item.body ? `${sender}: ${item.body}` : sender
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-current={isSelected ? "true" : undefined}
      className={cn(
        "flex w-full items-start gap-3 rounded-md py-2 pr-10 pl-2 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
        isSelected ? "bg-muted" : "hover:bg-muted/60"
      )}
    >
      <SenderAvatar item={item} />
      <div className="min-w-0 flex-1">
        <p
          className={cn(
            "truncate text-sm",
            unread ? "font-medium" : "text-muted-foreground"
          )}
        >
          {item.title}
        </p>
        <p className="truncate text-xs text-muted-foreground">{preview}</p>
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1.5 pt-0.5">
        <span className="text-xs text-muted-foreground">
          {compactTimeAgo(new Date(item.created_at))}
        </span>
        {unread && (
          <span
            role="img"
            aria-label="Unread"
            className="size-2 rounded-full bg-violet-500"
          />
        )}
      </div>
    </button>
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
