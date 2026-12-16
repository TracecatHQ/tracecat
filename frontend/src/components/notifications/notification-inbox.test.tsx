import { act, fireEvent, render, screen } from "@testing-library/react"
import type { NotificationRead } from "@/client"
import { NotificationInbox } from "@/components/notifications/notification-inbox"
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
    hasNextPage: false,
    fetchNextPage: jest.fn(),
    isFetchingNextPage: false,
  }),
  useUpdateNotification: () => ({ mutate: updateNotification }),
  useMarkAllNotificationsRead: () => ({ mutate: jest.fn(), isPending: false }),
}))

function renderInbox() {
  return render(
    <TooltipProvider>
      <NotificationInbox />
    </TooltipProvider>
  )
}

function detailTitle(): string | undefined {
  return screen.queryByRole("heading", { level: 3 })?.textContent ?? undefined
}

describe("NotificationInbox", () => {
  beforeEach(() => {
    listed = [unreadItem]
    deferUpdates = false
    pendingUpdates = []
    updateNotification.mockClear()
  })

  it("keeps showing an item after reading it removes it from the list", () => {
    const { rerender } = render(
      <TooltipProvider>
        <NotificationInbox />
      </TooltipProvider>
    )

    fireEvent.click(screen.getByText("Please review case 42"))
    rerender(
      <TooltipProvider>
        <NotificationInbox />
      </TooltipProvider>
    )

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

  it("keeps the selection cleared after a filter change", () => {
    deferUpdates = true
    renderInbox()

    fireEvent.click(screen.getByText("Please review case 42"))
    fireEvent.click(screen.getByRole("button", { name: "Unread" }))
    act(() => pendingUpdates.forEach((complete) => complete()))

    expect(detailTitle()).toBeUndefined()
    expect(screen.getByText("No notification selected")).toBeInTheDocument()
  })
})
