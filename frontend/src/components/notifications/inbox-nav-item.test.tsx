import { render, screen } from "@testing-library/react"
import { InboxNavItem } from "@/components/notifications/inbox-nav-item"
import { SidebarProvider } from "@/components/ui/sidebar"
import { TooltipProvider } from "@/components/ui/tooltip"
import { describeUnreadCount, formatUnreadCount } from "@/lib/notifications"

let unread = 0

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/ws-1/inbox",
}))

jest.mock("@/hooks/use-notifications", () => ({
  ...jest.requireActual("@/hooks/use-notifications"),
  useUnreadNotificationCount: () => ({ data: unread }),
}))

function renderItem() {
  window.matchMedia =
    window.matchMedia ||
    (() => ({
      matches: false,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }))
  return render(
    <TooltipProvider>
      <SidebarProvider>
        <InboxNavItem workspaceId="ws-1" />
      </SidebarProvider>
    </TooltipProvider>
  )
}

describe("InboxNavItem", () => {
  it("links to the inbox without a badge when nothing is unread", () => {
    unread = 0
    renderItem()
    expect(screen.getByRole("link", { name: "Inbox" })).toHaveAttribute(
      "href",
      "/workspaces/ws-1/inbox"
    )
    expect(screen.queryByLabelText(/unread notification/)).toBeNull()
  })

  it("shows the unread count as a badge", () => {
    unread = 3
    renderItem()
    expect(screen.getByLabelText("3 unread notifications")).toHaveTextContent(
      "3"
    )
  })

  it("caps the badge at 99+ and describes counts", () => {
    expect(formatUnreadCount(100)).toBe("99+")
    expect(describeUnreadCount(1)).toBe("1 unread notification")
  })
})
