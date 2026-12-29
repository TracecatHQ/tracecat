"use client"

import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  CheckCheckIcon,
  ListFilterIcon,
  MailIcon,
  MailOpenIcon,
  MoreHorizontalIcon,
} from "lucide-react"
import { useMemo } from "react"
import type { NotificationRead } from "@/client"
import {
  ALL_WORKSPACES,
  useNotificationInboxActions,
  useNotificationInboxState,
} from "@/components/notifications/notification-inbox-context"
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { SidebarContent } from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  type InboxFilter,
  useMarkAllNotificationsRead,
  useNotificationInbox,
  useUnreadNotificationCount,
} from "@/hooks/use-notifications"
import { useWorkspaceManager } from "@/lib/hooks"
import { describeSender } from "@/lib/notifications"
import { cn, shortTimeAgo } from "@/lib/utils"

const FILTER_TABS: { value: InboxFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "unread", label: "Unread" },
  { value: "archived", label: "Archived" },
]

const HEADER_ACTION_CLASS =
  "relative flex size-7 items-center justify-center rounded-md text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring disabled:pointer-events-none disabled:opacity-50 [&>svg]:size-3.5"

function toInboxFilter(value: string): InboxFilter {
  if (value === "unread" || value === "archived") {
    return value
  }
  return "all"
}

function compactTimeAgo(date: Date): string {
  return shortTimeAgo(date).replace(/ ago$/, "")
}

function emptyInboxMessage(
  filter: InboxFilter,
  workspaceFilter: string
): string {
  if (filter === "archived") {
    return "No archived notifications."
  }
  if (filter === "unread") {
    return "No unread notifications."
  }
  if (workspaceFilter !== ALL_WORKSPACES) {
    return "No notifications match these filters."
  }
  return "No notifications yet."
}

/**
 * Header actions for the notifications sidebar panel: overflow actions
 * (mark all read, reset filters) and workspace filter menu.
 */
export function NotificationsFilterMenu() {
  const {
    filter,
    setFilter,
    workspaceFilter,
    setWorkspaceFilter,
    workspaceId,
  } = useNotificationInboxState()
  const { workspaces } = useWorkspaceManager()
  const { mutate: markAllRead, isPending: markingAllRead } =
    useMarkAllNotificationsRead()

  const hasWorkspaceFilter = workspaceFilter !== ALL_WORKSPACES
  const hasAnyFilter = filter !== "all" || hasWorkspaceFilter

  const reset = () => {
    setFilter("all")
    setWorkspaceFilter(ALL_WORKSPACES)
  }

  return (
    <>
      <DropdownMenu>
        <Tooltip>
          <TooltipTrigger asChild>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                aria-label="Notification actions"
                className={HEADER_ACTION_CLASS}
              >
                <MoreHorizontalIcon />
              </button>
            </DropdownMenuTrigger>
          </TooltipTrigger>
          <TooltipContent side="bottom">More actions</TooltipContent>
        </Tooltip>
        <DropdownMenuContent align="end" className="w-48">
          <DropdownMenuItem
            className="gap-2 text-xs"
            disabled={markingAllRead || filter === "archived"}
            onSelect={() => markAllRead(workspaceId)}
          >
            <CheckCheckIcon className="size-3.5" />
            Mark all read
          </DropdownMenuItem>
          {hasAnyFilter ? (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem className="text-xs" onSelect={reset}>
                Reset filters
              </DropdownMenuItem>
            </>
          ) : null}
        </DropdownMenuContent>
      </DropdownMenu>
      <DropdownMenu>
        <Tooltip>
          <TooltipTrigger asChild>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                aria-label="Filter notifications"
                className={HEADER_ACTION_CLASS}
              >
                <ListFilterIcon />
                {hasWorkspaceFilter ? (
                  <span
                    aria-hidden="true"
                    className="absolute right-1 top-1 size-1.5 rounded-full bg-primary"
                  />
                ) : null}
              </button>
            </DropdownMenuTrigger>
          </TooltipTrigger>
          <TooltipContent side="bottom">Filter by workspace</TooltipContent>
        </Tooltip>
        <DropdownMenuContent
          align="end"
          className="max-h-[min(18rem,var(--radix-dropdown-menu-content-available-height))] w-56 overflow-x-hidden overflow-y-auto"
        >
          <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
            Workspace
          </DropdownMenuLabel>
          <DropdownMenuRadioGroup
            value={workspaceFilter}
            onValueChange={setWorkspaceFilter}
          >
            <DropdownMenuRadioItem value={ALL_WORKSPACES} className="text-xs">
              All workspaces
            </DropdownMenuRadioItem>
            {(workspaces ?? []).map((workspace) => (
              <DropdownMenuRadioItem
                key={workspace.id}
                value={workspace.id}
                className="text-xs"
              >
                <span className="truncate">{workspace.name}</span>
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
          {hasWorkspaceFilter ? (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className="text-xs"
                onSelect={() => setWorkspaceFilter(ALL_WORKSPACES)}
              >
                Reset workspace
              </DropdownMenuItem>
            </>
          ) : null}
        </DropdownMenuContent>
      </DropdownMenu>
    </>
  )
}

/**
 * Notifications list in the sidebar's secondary panel with pill filter tabs,
 * multi-line notification previews, and hover quick-action controls.
 */
export function NotificationsPanel() {
  const { filter, setFilter, workspaceFilter, workspaceId, selected } =
    useNotificationInboxState()
  const { select, update } = useNotificationInboxActions()
  const { workspaces } = useWorkspaceManager()
  const { data: unreadCount = 0 } = useUnreadNotificationCount()
  const workspaceNames = useMemo(
    () =>
      new Map(
        (workspaces ?? []).map((workspace) => [workspace.id, workspace.name])
      ),
    [workspaces]
  )
  const {
    data,
    isLoading,
    error,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useNotificationInbox({ filter, workspaceId })
  const items = data?.pages.flatMap((page) => page.items) ?? []
  const current = items.find((item) => item.id === selected?.id) ?? selected

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Tabs
        value={filter}
        onValueChange={(next) => setFilter(toInboxFilter(next))}
      >
        <TabsList
          aria-label="Notification filter"
          className="flex h-auto shrink-0 items-center justify-start gap-1 bg-transparent pb-2 pl-3 pr-2 pt-0"
        >
          {FILTER_TABS.map((tab) => (
            <TabsTrigger
              key={tab.value}
              value={tab.value}
              disableUnderline
              className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-normal text-muted-foreground transition-colors hover:bg-sidebar-accent/50 hover:text-sidebar-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring data-[state=active]:bg-sidebar-accent data-[state=active]:font-medium data-[state=active]:text-sidebar-foreground"
            >
              <span>{tab.label}</span>
              {tab.value === "unread" && unreadCount > 0 ? (
                <span className="tabular-nums text-muted-foreground">
                  {unreadCount > 99 ? "99+" : unreadCount}
                </span>
              ) : null}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
      <SidebarContent className="px-2 pb-2">
        {isLoading ? (
          <div className="space-y-2 px-1" aria-label="Loading notifications">
            {Array.from({ length: 5 }, (_, index) => (
              <Skeleton key={index} className="h-16 w-full rounded-lg" />
            ))}
          </div>
        ) : null}
        {!isLoading && error ? (
          <p className="px-2.5 py-3 text-xs text-muted-foreground">
            Failed to load notifications.
          </p>
        ) : null}
        {!isLoading && !error && items.length === 0 ? (
          <p className="px-2.5 py-3 text-xs text-muted-foreground">
            {emptyInboxMessage(filter, workspaceFilter)}
          </p>
        ) : null}
        {items.length > 0 ? (
          <ul className="space-y-0.5">
            {items.map((item) => (
              <NotificationRow
                key={item.id}
                item={item}
                workspaceName={workspaceNames.get(item.workspace_id)}
                isSelected={item.id === current?.id}
                onSelect={() => select(item)}
                onToggleRead={() => update(item, { read: !item.read_at })}
                onToggleArchived={() =>
                  update(item, { archived: !item.archived_at })
                }
              />
            ))}
            {hasNextPage ? (
              <li>
                <button
                  type="button"
                  disabled={isFetchingNextPage}
                  onClick={() => fetchNextPage()}
                  className="w-full rounded-lg px-2.5 py-2 text-left text-xs text-muted-foreground transition-colors hover:bg-sidebar-accent/60 hover:text-sidebar-foreground disabled:pointer-events-none disabled:opacity-50"
                >
                  {isFetchingNextPage ? "Loading..." : "Show more"}
                </button>
              </li>
            ) : null}
          </ul>
        ) : null}
      </SidebarContent>
    </div>
  )
}

function NotificationRow({
  item,
  workspaceName,
  isSelected,
  onSelect,
  onToggleRead,
  onToggleArchived,
}: {
  item: NotificationRead
  workspaceName: string | undefined
  isSelected: boolean
  onSelect: () => void
  onToggleRead: () => void
  onToggleArchived: () => void
}) {
  const unread = !item.read_at
  const metadata = [describeSender(item), workspaceName]
    .filter(Boolean)
    .join(" · ")

  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>
        <li className="group/notification relative">
          <button
            type="button"
            onClick={onSelect}
            className={cn(
              "flex w-full items-start gap-2.5 rounded-lg px-2.5 py-2.5 text-left outline-none transition-colors focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring",
              isSelected ? "bg-sidebar-accent" : "hover:bg-sidebar-accent/60"
            )}
          >
            <span
              role={unread ? "img" : undefined}
              aria-label={unread ? "Unread" : undefined}
              aria-hidden={unread ? undefined : true}
              title={unread ? "Unread" : undefined}
              className={cn(
                "mt-1.5 size-1.5 shrink-0 rounded-full",
                unread ? "bg-violet-500" : "bg-muted-foreground/35"
              )}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-start justify-between gap-2">
                <span
                  className={cn(
                    "line-clamp-2 text-[13px] leading-snug",
                    unread
                      ? "font-medium text-sidebar-foreground"
                      : "font-normal text-sidebar-foreground/75"
                  )}
                >
                  {item.title}
                </span>
                <span className="flex shrink-0 items-center gap-1.5 pt-0.5 text-[11px] tabular-nums text-muted-foreground group-hover/notification:invisible group-focus-within/notification:invisible">
                  <span>{compactTimeAgo(new Date(item.created_at))}</span>
                  {unread ? (
                    <span
                      aria-hidden="true"
                      className="size-1.5 rounded-full bg-violet-500"
                    />
                  ) : null}
                </span>
              </div>
              {item.body ? (
                <p className="mt-1 line-clamp-2 text-xs leading-snug text-muted-foreground">
                  {item.body}
                </p>
              ) : null}
              {metadata ? (
                <p className="mt-1 truncate text-xs text-muted-foreground/75">
                  {metadata}
                </p>
              ) : null}
            </div>
          </button>
          <div className="pointer-events-none absolute right-2 top-2 flex items-center gap-0.5 rounded-md border border-sidebar-border bg-sidebar p-0.5 opacity-0 transition-opacity group-hover/notification:pointer-events-auto group-hover/notification:opacity-100 group-focus-within/notification:pointer-events-auto group-focus-within/notification:opacity-100">
            <QuickActionButton
              label={item.read_at ? "Mark unread" : "Mark read"}
              onClick={onToggleRead}
            >
              {item.read_at ? <MailIcon /> : <MailOpenIcon />}
            </QuickActionButton>
            <QuickActionButton
              label={item.archived_at ? "Restore" : "Archive"}
              onClick={onToggleArchived}
            >
              {item.archived_at ? <ArchiveRestoreIcon /> : <ArchiveIcon />}
            </QuickActionButton>
          </div>
        </li>
      </ContextMenuTrigger>
      <ContextMenuContent className="w-44">
        <ContextMenuItem className="gap-2 text-xs" onSelect={onToggleRead}>
          {item.read_at ? (
            <MailIcon className="size-3.5" />
          ) : (
            <MailOpenIcon className="size-3.5" />
          )}
          {item.read_at ? "Mark unread" : "Mark read"}
        </ContextMenuItem>
        <ContextMenuItem className="gap-2 text-xs" onSelect={onToggleArchived}>
          {item.archived_at ? (
            <ArchiveRestoreIcon className="size-3.5" />
          ) : (
            <ArchiveIcon className="size-3.5" />
          )}
          {item.archived_at ? "Restore" : "Archive"}
        </ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  )
}

function QuickActionButton({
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
        <button
          type="button"
          aria-label={label}
          onClick={onClick}
          className="flex size-6 items-center justify-center rounded text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring [&>svg]:size-3.5"
        >
          {children}
        </button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  )
}
