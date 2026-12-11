import { fireEvent, render, screen } from "@testing-library/react"
import {
  describeSubscribers,
  SubscribeToggle,
} from "@/components/notifications/subscribe-toggle"
import { TooltipProvider } from "@/components/ui/tooltip"

let state: "subscribed" | "muted" | null = null
const setState = jest.fn()

jest.mock("@/hooks/use-subscription", () => ({
  useMySubscription: () => ({ data: { state }, isLoading: false }),
  useSubscribers: () => ({ data: { items: [], has_more: false } }),
  useSetMySubscription: () => ({ mutate: setState, isPending: false }),
}))

function renderToggle() {
  return render(
    <TooltipProvider>
      <SubscribeToggle
        workspaceId="ws-1"
        resourceType="case"
        resourceId="case-1"
      />
    </TooltipProvider>
  )
}

describe("SubscribeToggle", () => {
  beforeEach(() => setState.mockClear())

  it("subscribes when the user does not follow the resource", () => {
    state = null
    renderToggle()
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }))
    expect(setState).toHaveBeenCalledWith("subscribed")
  })

  it("mutes when the user follows the resource", () => {
    state = "subscribed"
    renderToggle()
    fireEvent.click(screen.getByRole("button", { name: "Mute" }))
    expect(setState).toHaveBeenCalledWith("muted")
  })

  it("subscribes again after muting", () => {
    state = "muted"
    renderToggle()
    fireEvent.click(screen.getByRole("button", { name: "Subscribe" }))
    expect(setState).toHaveBeenCalledWith("subscribed")
  })

  it("describes the subscriber count", () => {
    expect(describeSubscribers(0, false)).toBe("No one is subscribed yet")
    expect(describeSubscribers(1, false)).toBe("1 subscriber")
    expect(describeSubscribers(20, true)).toBe("20+ subscribers")
  })
})
