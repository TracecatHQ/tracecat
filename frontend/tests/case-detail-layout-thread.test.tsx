import "@testing-library/jest-dom"
import { fireEvent, render, screen } from "@testing-library/react"
import type React from "react"
import CaseDetailLayout from "@/app/workspaces/[workspaceId]/cases/[caseId]/layout"
import { useOptionalCaseCommentThread } from "@/components/cases/case-comment-thread-context"

const mockSetChatOpen = jest.fn()
let mockChatOpen = false

jest.mock("next/navigation", () => ({
  useParams: () => ({ caseId: "case-123" }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-123",
}))

jest.mock("@/hooks/use-auto-collapse-sidebar", () => ({
  useAutoCollapseSidebar: () => {},
}))

jest.mock("@/hooks/use-workspace-chat-open", () => ({
  useWorkspaceChatOpen: () => [mockChatOpen, mockSetChatOpen],
}))

jest.mock("@/components/ui/sidebar", () => ({
  SidebarInset: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="sidebar-inset">{children}</div>
  ),
}))

jest.mock("@/components/ui/resizable-sidebar", () => ({
  ResizableSidebar: ({ children }: { children: React.ReactNode }) => (
    <aside data-testid="right-sidebar">{children}</aside>
  ),
}))

jest.mock("@/components/nav/controls-header", () => ({
  ControlsHeader: ({ onToggleChat }: { onToggleChat?: () => void }) => (
    <header>
      {onToggleChat ? (
        <button type="button" onClick={onToggleChat}>
          Toggle Chat
        </button>
      ) : null}
    </header>
  ),
}))

jest.mock("@/components/cases/case-chat", () => ({
  CaseChat: ({ caseId }: { caseId: string }) => (
    <div data-testid="case-chat">Chat for {caseId}</div>
  ),
}))

jest.mock("@/components/cases/case-comments-section", () => ({
  CaseCommentThreadPanel: ({
    threadId,
    onClose,
  }: {
    threadId: string
    onClose: () => void
  }) => (
    <div data-testid="thread-panel">
      <span>Thread {threadId}</span>
      <button type="button" aria-label="Close thread" onClick={onClose}>
        Close
      </button>
    </div>
  ),
}))

function ThreadOpener() {
  const threadContext = useOptionalCaseCommentThread()
  return (
    <button
      type="button"
      onClick={() => threadContext?.openThread("root-comment-1")}
    >
      Open thread
    </button>
  )
}

describe("CaseDetailLayout comment thread sidebar", () => {
  beforeEach(() => {
    mockChatOpen = true
    mockSetChatOpen.mockReset()
  })

  it("replaces CaseChat with the thread panel, hides the chat collapse toggle, and restores on close", () => {
    render(
      <CaseDetailLayout>
        <ThreadOpener />
      </CaseDetailLayout>
    )

    expect(
      screen.getByRole("button", { name: "Toggle Chat" })
    ).toBeInTheDocument()
    expect(screen.getByTestId("case-chat")).toBeInTheDocument()
    expect(screen.queryByTestId("thread-panel")).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Open thread" }))

    expect(
      screen.queryByRole("button", { name: "Toggle Chat" })
    ).not.toBeInTheDocument()
    expect(screen.queryByTestId("case-chat")).not.toBeInTheDocument()
    expect(screen.getByTestId("thread-panel")).toHaveTextContent(
      "Thread root-comment-1"
    )

    fireEvent.click(screen.getByRole("button", { name: "Close thread" }))

    expect(
      screen.getByRole("button", { name: "Toggle Chat" })
    ).toBeInTheDocument()
    expect(screen.getByTestId("case-chat")).toBeInTheDocument()
    expect(screen.queryByTestId("thread-panel")).not.toBeInTheDocument()
  })
})
