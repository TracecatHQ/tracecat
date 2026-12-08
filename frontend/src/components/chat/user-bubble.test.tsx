import { fireEvent, render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  COLLAPSED_MESSAGE_HEIGHT,
  UserBubble,
} from "@/components/chat/user-bubble"

jest.mock("@/components/chat/smooth-response", () => ({
  SmoothResponse: ({ text }: { text: string }) => <p>{text}</p>,
}))

jest.mock("@/components/ai-elements/response", () => ({
  Response: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
}))

function mockScrollHeight(height: number) {
  return jest
    .spyOn(HTMLElement.prototype, "scrollHeight", "get")
    .mockReturnValue(height)
}

describe("UserBubble", () => {
  afterEach(() => {
    jest.restoreAllMocks()
  })

  it("folds a long message until it is expanded", () => {
    mockScrollHeight(COLLAPSED_MESSAGE_HEIGHT * 3)
    render(
      <UserBubble text="A long prompt" channelMessage={null} author={null} />
    )

    const toggle = screen.getByRole("button", { name: "Show more" })
    expect(toggle).toHaveAttribute("aria-expanded", "false")
    expect(
      screen.getByText("A long prompt").closest("[data-collapsed]")
    ).not.toBeNull()

    fireEvent.click(toggle)

    expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute(
      "aria-expanded",
      "true"
    )
    expect(
      screen.getByText("A long prompt").closest("[data-collapsed]")
    ).toBeNull()
  })

  it("expands when focus moves into the folded text", () => {
    mockScrollHeight(COLLAPSED_MESSAGE_HEIGHT * 3)
    render(
      <UserBubble text="A long prompt" channelMessage={null} author={null} />
    )

    fireEvent.focusIn(screen.getByText("A long prompt"))

    expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute(
      "aria-expanded",
      "true"
    )
  })

  it("shows a short message without a toggle", () => {
    mockScrollHeight(COLLAPSED_MESSAGE_HEIGHT - 20)
    render(<UserBubble text="Hi" channelMessage={null} author={null} />)

    expect(screen.getByText("Hi")).toBeInTheDocument()
    expect(screen.queryByRole("button")).not.toBeInTheDocument()
  })
})
