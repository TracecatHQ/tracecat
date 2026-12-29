import { act, fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { NotificationRead } from "@/client"
import { NotificationInbox } from "@/components/notifications/notification-inbox"
import { NotificationInboxProvider } from "@/components/notifications/notification-inbox-context"
import {
  NotificationsFilterMenu,
  NotificationsPanel,
} from "@/components/sidebar/notifications-panel"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"

const unreadItem: NotificationRead = {
  id: "n-1",
  workspace_id: "ws-1",
  type: "message",
  actor_type: "user",
  actor_name: "Alex Kim",
  title: "Please review case 42",
  body: "It escalated overnight.",
  link: "/workspaces/ws-1/cases",
  read_at: null,
  archived_at: null,
  created_at: "2026-12-11T10:00:00Z",
}

const readItem: NotificationRead = {
  ...unreadItem,
  id: "n-2",
  title: "Weekly summary",
  body: "Nothing new this week.",
  read_at: "2026-12-10T09:00:00Z",
  created_at: "2026-12-10T08:00:00Z",
}

// The list the server returns; marking the item read empties the Unread tab.
let listed: NotificationRead[] = [unreadItem]
// When set, updates wait here until the test completes them.
let deferUpdates = false
let pendingUpdates: (() => void)[] = []
const markAllRead = jest.fn()
const updateNotification = jest.fn(
  (
    variables: { notificationId: string },
    options?: { onSuccess?: (updated: NotificationRead) => void }
  ) => {
    const complete = () => {
      const updated = { ...unreadItem, read_at: "2026-12-11T10:01:00Z" }
      listed = listed.filter((item) => item.id !== variables.notificationId)
      options?.onSuccess?.(updated)
    }
    if (deferUpdates) {
      pendingUpdates.push(complete)
    } else {
      complete()
    }
    return variables
  }
)

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
}))

jest.mock("@/lib/hooks", () => ({
  useWorkspaceManager: () => ({
    workspaces: [{ id: "ws-1", name: "Synthetic workspace" }],
  }),
}))

jest.mock("@/hooks/use-notifications", () => ({
  useNotificationInbox: () => ({
    data: { pages: [{ items: listed }] },
    isLoading: false,
    error: null,
    hasNextPage: false,
    fetchNextPage: jest.fn(),
    isFetchingNextPage: false,
  }),
  useUpdateNotification: () => ({ mutate: updateNotification }),
  useMarkAllNotificationsRead: () => ({
    mutate: markAllRead,
    isPending: false,
  }),
  useUnreadNotificationCount: () => ({ data: 3 }),
}))

function InboxHarness() {
  return (
    <TooltipProvider>
      <SidebarProvider>
        <NotificationInboxProvider>
          <NotificationsFilterMenu />
          <NotificationsPanel />
          <NotificationInbox />
        </NotificationInboxProvider>
      </SidebarProvider>
    </TooltipProvider>
  )
}

function renderInbox() {
  return render(<InboxHarness />)
}

function detailTitle(): string | undefined {
  return screen.queryByRole("heading", { level: 3 })?.textContent ?? undefined
}

describe("NotificationInbox", () => {
  beforeEach(() => {
    window.matchMedia = jest.fn().mockReturnValue({
      matches: false,
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
    })
    listed = [unreadItem]
    deferUpdates = false
    pendingUpdates = []
    updateNotification.mockClear()
    markAllRead.mockClear()
  })

  it("keeps showing an item after reading it removes it from the list", () => {
    const { rerender } = renderInbox()

    fireEvent.click(screen.getByText("Please review case 42"))
    rerender(<InboxHarness />)

    expect(updateNotification).toHaveBeenCalledTimes(1)
    expect(
      screen.getByRole("heading", { name: "Please review case 42", level: 3 })
    ).toBeInTheDocument()
    expect(screen.getByText("It escalated overnight.")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Mark unread" })
    ).toBeInTheDocument()
  })

  it("keeps a newer selection when an earlier mark-read finishes", () => {
    listed = [unreadItem, readItem]
    deferUpdates = true
    renderInbox()

    fireEvent.click(screen.getByText("Please review case 42"))
    fireEvent.click(screen.getByText("Weekly summary"))
    act(() => pendingUpdates.forEach((complete) => complete()))

    expect(updateNotification).toHaveBeenCalledTimes(1)
    expect(detailTitle()).toBe("Weekly summary")
  })

  it("keeps the selection cleared after a filter change", async () => {
    const user = userEvent.setup()
    deferUpdates = true
    renderInbox()

    fireEvent.click(screen.getByText("Please review case 42"))
    await user.click(screen.getByRole("tab", { name: /Unread/i }))
    act(() => pendingUpdates.forEach((complete) => complete()))

    expect(detailTitle()).toBeUndefined()
    expect(screen.getByText("No notification selected")).toBeInTheDocument()
  })

  it("marks all notifications read from the panel overflow menu", async () => {
    const user = userEvent.setup()
    renderInbox()

    await user.click(
      screen.getByRole("button", { name: "Notification actions" })
    )
    await user.click(screen.getByRole("menuitem", { name: "Mark all read" }))

    expect(markAllRead).toHaveBeenCalledWith(undefined)
  })

  it("shows unread count on the Unread tab and body preview in rows", () => {
    renderInbox()

    expect(screen.getByRole("tab", { name: /Unread\s*3/i })).toBeInTheDocument()
    expect(screen.getByText("It escalated overnight.")).toBeInTheDocument()
  })

  it("renders a mobile sidebar trigger in both empty and detail states", () => {
    renderInbox()

    expect(
      screen.getByRole("button", { name: "Toggle Sidebar" })
    ).toBeInTheDocument()

    fireEvent.click(screen.getByText("Please review case 42"))

    expect(
      screen.getByRole("button", { name: "Toggle Sidebar" })
    ).toBeInTheDocument()
  })

  it("supports arrow-key navigation across filter tabs and row context menu", async () => {
    const user = userEvent.setup()
    renderInbox()

    const allTab = screen.getByRole("tab", { name: "All" })
    act(() => allTab.focus())
    await user.keyboard("{ArrowRight}")

    expect(screen.getByRole("tab", { name: /Unread/i })).toHaveFocus()

    fireEvent.contextMenu(screen.getByText("Please review case 42"))

    expect(
      await screen.findByRole("menuitem", { name: "Mark read" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("menuitem", { name: "Archive" })
    ).toBeInTheDocument()
  })
})
