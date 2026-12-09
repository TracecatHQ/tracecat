import { render, screen, waitFor } from "@testing-library/react"
import { type ReactNode, useEffect } from "react"
import SessionsRouteLayout, {
  useSessionChat,
} from "@/app/workspaces/[workspaceId]/sessions/layout"
import { triggersGetTriggerRunOrigin } from "@/client"
import type { SessionListItem } from "@/lib/agents"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  triggersGetTriggerRunOrigin: jest.fn(),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/components/nav/controls-header", () => ({
  ControlsHeader: () => <div data-testid="controls-header" />,
}))

jest.mock("@/components/sessions/session-chat", () => ({
  SessionChat: () => <div data-testid="session-chat" />,
}))

jest.mock("@/components/ui/resizable-sidebar", () => ({
  ResizableSidebar: ({ children }: { children: ReactNode }) => (
    <aside>{children}</aside>
  ),
}))

jest.mock("@/components/ui/sidebar", () => ({
  SidebarInset: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
}))

function makeSession(
  overrides: Partial<SessionListItem> = {}
): SessionListItem {
  return {
    id: "session-1",
    title: "Triage alert",
    entity_type: "agent_preset",
    entity_id: "preset-1",
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
    parent_workflow: null,
    trigger: null,
    created_by: null,
    statusGroup: "completed",
    derivedStatus: "COMPLETED",
    statusLabel: "Completed",
    statusPriority: 7,
    statusTone: "success",
    pendingApprovalCount: 0,
    lastError: null,
    channelThread: null,
    ...overrides,
  }
}

function SelectSessionOnMount({ session }: { session: SessionListItem }) {
  const { setSelectedSession, setChatOpen } = useSessionChat()
  useEffect(() => {
    setSelectedSession(session)
    setChatOpen(true)
  }, [session, setSelectedSession, setChatOpen])
  return null
}

function renderLayout(session: SessionListItem) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <SessionsRouteLayout>
        <SelectSessionOnMount session={session} />
      </SessionsRouteLayout>
    </QueryClientProvider>
  )
}

describe("SessionsRouteLayout", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    jest.mocked(triggersGetTriggerRunOrigin).mockResolvedValue({
      trigger_id: "trigger-1",
      name: "New uploads",
      kind: "object_storage",
    })
  })

  it("shows Started by link in the session header for a trigger-started session", async () => {
    renderLayout(makeSession({ created_by: null }))

    expect(await screen.findByText("Started by")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "New uploads" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/triggers/trigger-1"
    )
    expect(triggersGetTriggerRunOrigin).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      wfExecId: undefined,
      sessionId: "session-1",
    })
  })

  it("hides Started by and skips origin lookup for a person-started session", async () => {
    renderLayout(
      makeSession({
        created_by: {
          id: "user-1",
          email: "analyst@example.com",
          first_name: "Alex",
          last_name: "Rivera",
        },
      })
    )

    expect(await screen.findByText("Triage alert")).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.queryByText("Started by")).not.toBeInTheDocument()
    })
    expect(triggersGetTriggerRunOrigin).not.toHaveBeenCalled()
  })
})
