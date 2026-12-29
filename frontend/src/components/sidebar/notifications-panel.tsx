"use client"

import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  CheckCheckIcon,
  ListFilterIcon,
  MailIcon,
  MailOpenIcon,
} from "lucide-react"
import {
  ALL_WORKSPACES,
  useNotificationInboxActions,
  useNotificationInboxState,
} from "@/components/notifications/notification-inbox-context"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  type InboxFilter,
  useMarkAllNotificationsRead,
  useNotificationInbox,
} from "@/hooks/use-notifications"
import { useWorkspaceManager } from "@/lib/hooks"
import { cn, shortTimeAgo } from "@/lib/utils"

const FILTER_OPTIONS: { value: InboxFilter; label: string }[] = [
  { value: "all", label: "Inbox" },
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
 * Header actions for the notifications sidebar panel: mark all read and
 * filter by view or workspace.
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

  const activeCount =
    (filter !== "all" ? 1 : 0) + (workspaceFilter !== ALL_WORKSPACES ? 1 : 0)

  const reset = () => {
    setFilter("all")
    setWorkspaceFilter(ALL_WORKSPACES)
  }

  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label="Mark all read"
            disabled={markingAllRead || filter === "archived"}
            onClick={() => markAllRead(workspaceId)}
            className={HEADER_ACTION_CLASS}
          >
            <CheckCheckIcon />
          </button>
        </TooltipTrigger>
        <TooltipContent side="bottom">Mark all read</TooltipContent>
      </Tooltip>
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
                {activeCount > 0 ? (
                  <span
                    aria-hidden="true"
                    className="absolute right-1 top-1 size-1.5 rounded-full bg-primary"
                  />
                ) : null}
              </button>
            </DropdownMenuTrigger>
          </TooltipTrigger>
          <TooltipContent side="bottom">Filter notifications</TooltipContent>
        </Tooltip>
        <DropdownMenuContent align="start" className="w-52">
          <DropdownMenuRadioGroup
            value={filter}
            onValueChange={(next) => setFilter(toInboxFilter(next))}
          >
            {FILTER_OPTIONS.map((option) => (
              <DropdownMenuRadioItem
                key={option.value}
                value={option.value}
                className="text-xs"
              >
                {option.label}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
          <DropdownMenuSeparator />
          <DropdownMenuSub>
            <DropdownMenuSubTrigger className="text-xs">
              Workspace
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent className="max-h-[min(18rem,var(--radix-dropdown-menu-content-available-height))] overflow-x-hidden overflow-y-auto">
              <DropdownMenuRadioGroup
                value={workspaceFilter}
                onValueChange={setWorkspaceFilter}
              >
                <DropdownMenuRadioItem
                  value={ALL_WORKSPACES}
                  className="text-xs"
                >
                  All workspaces
                </DropdownMenuRadioItem>
                {(workspaces ?? []).map((workspace) => (
                  <DropdownMenuRadioItem
                    key={workspace.id}
                    value={workspace.id}
                    className="text-xs"
                  >
                    {workspace.name}
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
          {activeCount > 0 ? (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem className="text-xs" onSelect={reset}>
                Reset filters
              </DropdownMenuItem>
            </>
          ) : null}
        </DropdownMenuContent>
      </DropdownMenu>
    </>
  )
}

/**
 * Notifications list in the sidebar's secondary panel, styled to match the
 * chat sessions panel.
 */
export function NotificationsPanel() {
  const { filter, workspaceFilter, workspaceId, selected } =
    useNotificationInboxState()
  const { select, update } = useNotificationInboxActions()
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
    <SidebarContent>
      <SidebarGroup className="pt-0">
        <SidebarGroupContent>
          {isLoading ? (
            <div className="space-y-1 px-2" aria-label="Loading notifications">
              {Array.from({ length: 5 }, (_, index) => (
                <Skeleton key={index} className="h-7 w-full" />
              ))}
            </div>
          ) : null}
          {!isLoading && error ? (
            <p className="px-2 text-xs text-muted-foreground">
              Failed to load notifications.
            </p>
          ) : null}
          {!isLoading && !error && items.length === 0 ? (
            <p className="px-2 text-xs text-muted-foreground">
              {emptyInboxMessage(filter, workspaceFilter)}
            </p>
          ) : null}
          <SidebarMenu>
            {items.map((item) => {
              const unread = !item.read_at
              return (
                <RowMenuTarget key={item.id}>
                  <SidebarMenuItem className="flex items-center">
                    <SidebarMenuButton
                      isActive={item.id === current?.id}
                      onClick={() => select(item)}
                      className="min-w-0 flex-1 text-xs"
                    >
                      <span
                        role={unread ? "img" : undefined}
                        aria-label={unread ? "Unread" : undefined}
                        aria-hidden={unread ? undefined : true}
                        title={unread ? "Unread" : undefined}
                        className={cn(
                          "size-1.5 shrink-0 rounded-full",
                          unread ? "bg-violet-500" : "bg-transparent"
                        )}
                      />
                      <span
                        className={cn(
                          "truncate",
                          unread ? "font-medium" : "text-muted-foreground"
                        )}
                      >
                        {item.title}
                      </span>
                      <span className="ml-auto shrink-0 text-[10px] text-muted-foreground">
                        {shortTimeAgo(new Date(item.created_at))}
                      </span>
                    </SidebarMenuButton>
                    <RowMenu>
                      <RowMenuButton
                        label="Notification actions"
                        className="shrink-0 opacity-0 group-hover/menu-item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100"
                      />
                      <RowMenuContent>
                        <RowMenuItem
                          onSelect={() => update(item, { read: !item.read_at })}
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
                  </SidebarMenuItem>
                </RowMenuTarget>
              )
            })}
            {hasNextPage ? (
              <SidebarMenuItem>
                <SidebarMenuButton
                  disabled={isFetchingNextPage}
                  onClick={() => fetchNextPage()}
                  className="text-xs text-muted-foreground"
                >
                  <span>{isFetchingNextPage ? "Loading..." : "Show more"}</span>
                </SidebarMenuButton>
              </SidebarMenuItem>
            ) : null}
          </SidebarMenu>
        </SidebarGroupContent>
      </SidebarGroup>
    </SidebarContent>
  )
}
