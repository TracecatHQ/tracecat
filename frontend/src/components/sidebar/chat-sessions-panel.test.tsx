import { act, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  ChatSessionsFilterMenu,
  ChatSessionsPanel,
} from "@/components/sidebar/chat-sessions-panel"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"
import { DEFAULT_SESSION_FILTERS } from "@/lib/sessions"
import {
  WORKSPACE_CHAT_LOCATION_EVENT,
  WORKSPACE_CHAT_NEW_EVENT,
} from "@/lib/workspace-chat-location"

const useSessions = jest.fn()
let pathname = "/workspaces/workspace-1/chat"

jest.mock("next/navigation", () => ({
  usePathname: () => pathname,
}))
jest.mock("@/hooks/use-sessions", () => ({
  useSessions: (options: unknown) => useSessions(options),
}))

function session(id: string, title: string) {
  return {
    id,
    title,
    statusLabel: "Completed",
    statusTone: "success",
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
  }
}

function sessionsResult(sessions: unknown[], overrides = {}) {
  return {
    sessions,
    isLoading: false,
    error: null,
    hasMore: false,
    isLoadingMore: false,
    loadMore: jest.fn(),
    ...overrides,
  }
}

function renderPanel(scope: "mine" | "team" = "mine") {
  return render(
    <TooltipProvider>
      <SidebarProvider>
        <ChatSessionsPanel
          basePath="/workspaces/workspace-1"
          scope={scope}
          filters={DEFAULT_SESSION_FILTERS}
          orderBy="updated_at"
        />
      </SidebarProvider>
    </TooltipProvider>
  )
}

describe("ChatSessionsPanel", () => {
  beforeEach(() => {
    window.matchMedia = jest.fn().mockReturnValue({
      matches: false,
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
    })
    pathname = "/workspaces/workspace-1/chat"
    window.history.replaceState(null, "", pathname)
    useSessions.mockReset()
  })

  it("links each chat and marks the open one", () => {
    pathname = "/workspaces/workspace-1/chat/chat-2"
    window.history.replaceState(null, "", pathname)
    useSessions.mockReturnValue(
      sessionsResult([session("chat-1", "First"), session("chat-2", "Second")])
    )

    renderPanel()

    expect(screen.getByRole("link", { name: /First/ })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/chat/chat-1"
    )
    expect(screen.getByRole("link", { name: /Second/ })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.getByRole("link", { name: "New chat" })).toHaveAttribute(
      "data-active",
      "false"
    )
  })

  it("marks the chat the draft route rewrote the URL to", () => {
    useSessions.mockReturnValue(sessionsResult([session("chat-1", "First")]))
    renderPanel()
    expect(screen.getByRole("link", { name: /First/ })).toHaveAttribute(
      "data-active",
      "false"
    )

    // The chat view mirrors its session into the URL without a navigation, so
    // the router pathname stays on the draft route.
    act(() => {
      window.history.replaceState(null, "", `${pathname}/chat-1`)
      window.dispatchEvent(new Event(WORKSPACE_CHAT_LOCATION_EVENT))
    })

    expect(screen.getByRole("link", { name: /First/ })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.getByRole("link", { name: "New chat" })).toHaveAttribute(
      "data-active",
      "false"
    )
  })

  it("asks the mounted draft route for a new chat", async () => {
    useSessions.mockReturnValue(sessionsResult([]))
    const onNewChat = jest.fn()
    window.addEventListener(WORKSPACE_CHAT_NEW_EVENT, onNewChat)
    renderPanel()

    await userEvent.click(screen.getByRole("link", { name: "New chat" }))

    window.removeEventListener(WORKSPACE_CHAT_NEW_EVENT, onNewChat)
    expect(onNewChat).toHaveBeenCalledTimes(1)
  })

  it("leaves a deep-linked chat to reset by navigating", async () => {
    pathname = "/workspaces/workspace-1/chat/chat-1"
    window.history.replaceState(null, "", pathname)
    useSessions.mockReturnValue(sessionsResult([]))
    const onNewChat = jest.fn()
    window.addEventListener(WORKSPACE_CHAT_NEW_EVENT, onNewChat)
    renderPanel()

    await userEvent.click(screen.getByRole("link", { name: "New chat" }))

    window.removeEventListener(WORKSPACE_CHAT_NEW_EVENT, onNewChat)
    expect(onNewChat).not.toHaveBeenCalled()
  })

  it("lists the chats the viewer started or joined by default", () => {
    useSessions.mockReturnValue(sessionsResult([]))

    renderPanel()

    expect(useSessions).toHaveBeenCalledWith(
      expect.objectContaining({
        filters: expect.objectContaining({
          entityType: "all",
          createdBy: null,
        }),
        participating: true,
        orderBy: "updated_at",
        sort: "desc",
      })
    )
    expect(screen.getByText("No chats yet.")).toBeVisible()
  })

  it("lists every member's chats for the team scope", () => {
    useSessions.mockReturnValue(sessionsResult([]))

    renderPanel("team")

    expect(useSessions).toHaveBeenCalledWith(
      expect.objectContaining({
        filters: expect.objectContaining({ entityType: "copilot" }),
        participating: false,
      })
    )
  })

  it("loads more chats on request", async () => {
    const loadMore = jest.fn()
    useSessions.mockReturnValue(
      sessionsResult([session("chat-1", "First")], { hasMore: true, loadMore })
    )

    renderPanel()
    await userEvent.click(screen.getByRole("button", { name: "Show more" }))

    expect(loadMore).toHaveBeenCalled()
  })
})

describe("ChatSessionsFilterMenu", () => {
  it("switches scope and toggles a status", async () => {
    const onScopeChange = jest.fn()
    const onFiltersChange = jest.fn()
    render(
      <TooltipProvider>
        <ChatSessionsFilterMenu
          scope="mine"
          onScopeChange={onScopeChange}
          filters={DEFAULT_SESSION_FILTERS}
          onFiltersChange={onFiltersChange}
          orderBy="updated_at"
          onOrderByChange={jest.fn()}
        />
      </TooltipProvider>
    )

    await userEvent.click(screen.getByRole("button", { name: "Filter chats" }))
    await userEvent.click(
      screen.getByRole("menuitemradio", { name: "Team chats" })
    )
    expect(onScopeChange).toHaveBeenCalledWith("team")

    await userEvent.click(screen.getByRole("button", { name: "Filter chats" }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Status" }))
    await userEvent.click(
      await screen.findByRole("menuitemcheckbox", { name: "Running" })
    )
    expect(onFiltersChange).toHaveBeenCalledWith(
      expect.objectContaining({ statuses: ["running"] })
    )
  })
})
