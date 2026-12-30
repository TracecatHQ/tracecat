"use client"

import { ListFilterIcon, PlusIcon } from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import { useState } from "react"
import type { AgentSessionStatusGroup } from "@/client"
import {
  DATE_PRESET_OPTIONS,
  isDateFilterActive,
} from "@/components/cases/case-filter-chips"
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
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
import { useLocalStorage } from "@/hooks/use-local-storage"
import { useSessions } from "@/hooks/use-sessions"
import type { AgentStatusTone } from "@/lib/agents"
import type { CaseDateFilterValue, CaseDatePreset } from "@/lib/case-query"
import {
  DEFAULT_SESSION_FILTERS,
  type SessionFilters,
  type SessionOrderBy,
} from "@/lib/sessions"
import { cn, shortTimeAgo } from "@/lib/utils"
import {
  useWorkspaceChatPathname,
  WORKSPACE_CHAT_NEW_EVENT,
} from "@/lib/workspace-chat-location"

/** Whose chats the panel lists. */
export type ChatSessionsScope = "mine" | "team"

const STATUS_OPTIONS: { value: AgentSessionStatusGroup; label: string }[] = [
  { value: "running", label: "Running" },
  { value: "approval_required", label: "Approval required" },
  { value: "completed", label: "Completed" },
  { value: "error", label: "Error" },
]

const SORT_OPTIONS: { value: SessionOrderBy; label: string }[] = [
  { value: "updated_at", label: "Updated time" },
  { value: "created_at", label: "Created time" },
]

const TONE_DOT_CLASS: Record<AgentStatusTone, string> = {
  danger: "bg-red-500",
  warning: "bg-amber-500",
  success: "bg-emerald-500",
  info: "bg-sky-500",
  neutral: "bg-muted-foreground/40",
}

const PRESET_NONE = "any"

function presetOf(filter: CaseDateFilterValue): string {
  return filter.type === "preset" && filter.value !== null
    ? filter.value
    : PRESET_NONE
}

function toDateFilter(value: string): CaseDateFilterValue {
  const preset: CaseDatePreset =
    DATE_PRESET_OPTIONS.find((option) => option.value === value)?.value ?? null
  return { type: "preset", value: preset }
}

function DatePresetSubmenu({
  label,
  value,
  onChange,
}: {
  label: string
  value: CaseDateFilterValue
  onChange: (value: CaseDateFilterValue) => void
}) {
  return (
    <DropdownMenuSub>
      <DropdownMenuSubTrigger className="text-xs">
        {label}
      </DropdownMenuSubTrigger>
      <DropdownMenuSubContent>
        <DropdownMenuRadioGroup
          value={presetOf(value)}
          onValueChange={(next) => onChange(toDateFilter(next))}
        >
          {DATE_PRESET_OPTIONS.map((option) => (
            <DropdownMenuRadioItem
              key={option.value ?? PRESET_NONE}
              value={option.value ?? PRESET_NONE}
              className="text-xs"
            >
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuSubContent>
    </DropdownMenuSub>
  )
}

/**
 * Filter menu for the chat sessions panel: whose chats, status, updated and
 * created time, and sort column.
 */
export function ChatSessionsFilterMenu({
  scope,
  onScopeChange,
  filters,
  onFiltersChange,
  orderBy,
  onOrderByChange,
}: {
  scope: ChatSessionsScope
  onScopeChange: (scope: ChatSessionsScope) => void
  filters: SessionFilters
  onFiltersChange: (filters: SessionFilters) => void
  orderBy: SessionOrderBy
  onOrderByChange: (orderBy: SessionOrderBy) => void
}) {
  const activeCount =
    (scope === "team" ? 1 : 0) +
    (filters.statuses.length > 0 ? 1 : 0) +
    (isDateFilterActive(filters.updatedAfter) ? 1 : 0) +
    (isDateFilterActive(filters.createdAfter) ? 1 : 0)
  const reset = () => {
    onScopeChange("mine")
    onFiltersChange(DEFAULT_SESSION_FILTERS)
    onOrderByChange("updated_at")
  }
  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              aria-label="Filter chats"
              className="relative flex size-7 items-center justify-center rounded-md text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring [&>svg]:size-3.5"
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
        <TooltipContent side="bottom">Filter chats</TooltipContent>
      </Tooltip>
      <DropdownMenuContent align="start" className="w-52">
        <DropdownMenuRadioGroup
          value={scope}
          onValueChange={(next) =>
            onScopeChange(next === "team" ? "team" : "mine")
          }
        >
          <DropdownMenuRadioItem value="mine" className="text-xs">
            My chats
          </DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="team" className="text-xs">
            Team chats
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuSub>
          <DropdownMenuSubTrigger className="text-xs">
            Status
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent>
            {STATUS_OPTIONS.map((option) => (
              <DropdownMenuCheckboxItem
                key={option.value}
                className="text-xs"
                checked={filters.statuses.includes(option.value)}
                onSelect={(event) => event.preventDefault()}
                onCheckedChange={(checked) =>
                  onFiltersChange({
                    ...filters,
                    statuses: checked
                      ? [...filters.statuses, option.value]
                      : filters.statuses.filter(
                          (status) => status !== option.value
                        ),
                  })
                }
              >
                {option.label}
              </DropdownMenuCheckboxItem>
            ))}
          </DropdownMenuSubContent>
        </DropdownMenuSub>
        <DatePresetSubmenu
          label="Updated"
          value={filters.updatedAfter}
          onChange={(updatedAfter) =>
            onFiltersChange({ ...filters, updatedAfter })
          }
        />
        <DatePresetSubmenu
          label="Created"
          value={filters.createdAfter}
          onChange={(createdAfter) =>
            onFiltersChange({ ...filters, createdAfter })
          }
        />
        <DropdownMenuSeparator />
        <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
          Sort by
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={orderBy}
          onValueChange={(next) =>
            onOrderByChange(next === "created_at" ? "created_at" : "updated_at")
          }
        >
          {SORT_OPTIONS.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              className="text-xs"
            >
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        {activeCount > 0 || orderBy !== "updated_at" ? (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem className="text-xs" onSelect={reset}>
              Reset filters
            </DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** Filter state of the chat sessions panel, kept per browser. */
export function useChatSessionsPanelState() {
  const [scope, setScope] = useLocalStorage<ChatSessionsScope>(
    "chat-sessions-panel-scope",
    "mine"
  )
  const [orderBy, setOrderBy] = useLocalStorage<SessionOrderBy>(
    "chat-sessions-panel-order",
    "updated_at"
  )
  const [filters, setFilters] = useState<SessionFilters>(
    DEFAULT_SESSION_FILTERS
  )
  return { scope, setScope, orderBy, setOrderBy, filters, setFilters }
}

/**
 * Workspace chat sessions in the sidebar's secondary panel. Each row opens
 * the chat at /chat/:chatId.
 */
export function ChatSessionsPanel({
  basePath,
  scope,
  filters,
  orderBy,
}: {
  /** `/workspaces/:workspaceId` */
  basePath: string
  scope: ChatSessionsScope
  filters: SessionFilters
  orderBy: SessionOrderBy
}) {
  const pathname = useWorkspaceChatPathname()
  const routerPathname = usePathname()
  const chatPath = `${basePath}/chat`
  const activeChatId = pathname?.startsWith(`${chatPath}/`)
    ? pathname.slice(chatPath.length + 1).split("/")[0]
    : undefined
  const { sessions, isLoading, error, hasMore, isLoadingMore, loadMore } =
    useSessions({
      filters: {
        ...filters,
        // "Mine" also lists channel sessions the viewer sent a message in.
        entityType: scope === "mine" ? "all" : "copilot",
        createdBy: null,
      },
      participating: scope === "mine",
      orderBy,
      sort: "desc",
    })

  // On the draft route the chat rewrites the URL to the session it creates
  // without a navigation, so the link below would be a no-op there. A
  // deep-linked session is a different route and resets by navigating.
  const startNewChat = () => {
    if (routerPathname === chatPath) {
      window.dispatchEvent(new Event(WORKSPACE_CHAT_NEW_EVENT))
    }
  }

  const hasFilters =
    filters.statuses.length > 0 ||
    isDateFilterActive(filters.updatedAfter) ||
    isDateFilterActive(filters.createdAfter)

  return (
    <SidebarContent>
      <SidebarGroup className="pt-0">
        <SidebarGroupContent>
          <SidebarMenu>
            <SidebarMenuItem>
              <SidebarMenuButton asChild isActive={pathname === chatPath}>
                <Link href={chatPath} onClick={startNewChat}>
                  <PlusIcon />
                  <span>New chat</span>
                </Link>
              </SidebarMenuButton>
            </SidebarMenuItem>
          </SidebarMenu>
        </SidebarGroupContent>
      </SidebarGroup>
      <SidebarGroup className="pt-0">
        <SidebarGroupContent>
          {isLoading ? (
            <div className="space-y-1 px-2" aria-label="Loading chats">
              {Array.from({ length: 5 }, (_, index) => (
                <Skeleton key={index} className="h-7 w-full" />
              ))}
            </div>
          ) : null}
          {!isLoading && error ? (
            <p className="px-2 text-xs text-muted-foreground">
              Failed to load chats.
            </p>
          ) : null}
          {!isLoading && !error && sessions.length === 0 ? (
            <p className="px-2 text-xs text-muted-foreground">
              {hasFilters ? "No chats match these filters." : "No chats yet."}
            </p>
          ) : null}
          <SidebarMenu>
            {sessions.map((session) => (
              <RowMenuTarget key={session.id}>
                <SidebarMenuItem>
                  <SidebarMenuButton
                    asChild
                    isActive={session.id === activeChatId}
                    className={cn(
                      "text-xs",
                      // The menu button sits inside the row: highlight the row
                      // with it, and make room for it while it shows.
                      "group-hover/menu-item:bg-sidebar-accent group-hover/menu-item:pr-8 group-hover/menu-item:text-sidebar-accent-foreground",
                      "group-has-[button:focus-visible]/menu-item:bg-sidebar-accent group-has-[button:focus-visible]/menu-item:pr-8",
                      "group-has-[button[data-state=open]]/menu-item:bg-sidebar-accent group-has-[button[data-state=open]]/menu-item:pr-8"
                    )}
                  >
                    <Link href={`${chatPath}/${session.id}`}>
                      <span
                        role="img"
                        aria-label={session.statusLabel}
                        title={session.statusLabel}
                        className={cn(
                          "size-1.5 shrink-0 rounded-full",
                          TONE_DOT_CLASS[session.statusTone]
                        )}
                      />
                      <span className="truncate">
                        {session.title || "Untitled chat"}
                      </span>
                      <span className="ml-auto shrink-0 text-[10px] text-muted-foreground">
                        {shortTimeAgo(
                          new Date(
                            orderBy === "created_at"
                              ? session.created_at
                              : session.updated_at
                          )
                        )}
                      </span>
                    </Link>
                  </SidebarMenuButton>
                  <RowMenu>
                    <RowMenuButton className="absolute right-0.5 top-0 opacity-0 hover:bg-transparent group-hover/menu-item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100 [@media(hover:none)]:hidden" />
                    <RowMenuContent>
                      <RowMenuItem asChild>
                        <Link href={`${chatPath}/${session.id}`}>
                          Open chat
                        </Link>
                      </RowMenuItem>
                    </RowMenuContent>
                  </RowMenu>
                </SidebarMenuItem>
              </RowMenuTarget>
            ))}
            {hasMore ? (
              <SidebarMenuItem>
                <SidebarMenuButton
                  disabled={isLoadingMore}
                  onClick={loadMore}
                  className="text-xs text-muted-foreground"
                >
                  <span>{isLoadingMore ? "Loading..." : "Show more"}</span>
                </SidebarMenuButton>
              </SidebarMenuItem>
            ) : null}
          </SidebarMenu>
        </SidebarGroupContent>
      </SidebarGroup>
    </SidebarContent>
  )
}
