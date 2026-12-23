import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react"
import type { ReactNode } from "react"
import {
  type AgentSessionsSearchSessionsResponse,
  agentSessionsGetSessionVercel,
  agentSessionsSearchSessions,
} from "@/client"
import { CaseAgentSessionsPanel } from "@/components/cases/case-agent-sessions-panel"
import { SessionsHeader } from "@/components/sessions/sessions-header"
import { TooltipProvider } from "@/components/ui/tooltip"
import { useCaseAgentSessions, useSessions } from "@/hooks/use-sessions"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import {
  DEFAULT_SESSION_FILTERS,
  DEFAULT_SESSION_SORT,
  getSessionsHrefWithoutCaseFilter,
  parseSessionsCaseId,
  SESSION_COLUMN_IDS,
} from "@/lib/sessions"

const mockUseScopeCheck = jest.fn<boolean | undefined, [string]>()
let mockCaseAddonsEnabled = true
let mockEntitlementsLoading = false

jest.mock("@/client", () => ({
  approvalsDeleteApproval: jest.fn(),
  agentSessionsGetSessionVercel: jest.fn(),
  agentSessionsSearchSessions: jest.fn(),
  mcpIntegrationsListMcpIntegrations: jest.fn(),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockUseScopeCheck(scope),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) =>
      key === "case_addons" && mockCaseAddonsEnabled,
    isLoading: mockEntitlementsLoading,
  }),
}))

jest.mock("@/components/sessions/session-chat", () => {
  const { useContext, useEffect } = jest.requireActual("react")
  const { TranscriptOutlineContext } = jest.requireActual(
    "@/components/chat/transcript-outline"
  )
  return {
    // Reports a one-entry outline, as the real transcript does.
    SessionChat: ({ session }: { session: { id: string } }) => {
      const report = useContext(TranscriptOutlineContext)
      useEffect(() => {
        report?.([
          {
            id: `prompt-${session.id}`,
            kind: "prompt",
            label: `Prompt of ${session.id}`,
            toolCallCount: 0,
          },
        ])
      }, [report, session.id])
      return <div data-testid="transcript">{session.id}</div>
    },
  }
})

jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-1" } }),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({ members: [] }),
}))

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: () => ({ presets: [] }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

const CASE_ID = "11111111-1111-4111-8111-111111111111"
const OTHER_CASE_ID = "22222222-2222-4222-8222-222222222222"
const EMPTY_PAGE: AgentSessionsSearchSessionsResponse = {
  items: [],
  has_more: false,
  next_cursor: null,
}
const CASE_ITEM: AgentSessionsSearchSessionsResponse["items"][number] = {
  id: "session-item-1",
  type: "agent_run",
  title: "Case run",
  preview: "",
  status: "completed",
  status_group: "completed",
  unread: false,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  source_id: "agent-session-1",
  source_type: "agent_session",
}

function createWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>{children}</TooltipProvider>
      </QueryClientProvider>
    )
  }
}

describe("Sessions case filtering", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockUseScopeCheck.mockReturnValue(true)
    mockCaseAddonsEnabled = true
    mockEntitlementsLoading = false
  })

  it("validates case URL state and preserves unrelated state when clearing", () => {
    expect(parseSessionsCaseId(CASE_ID)).toBe(CASE_ID)
    expect(parseSessionsCaseId("not-a-case-id")).toBeNull()
    expect(parseSessionsCaseId(null)).toBeNull()
    expect(
      getSessionsHrefWithoutCaseFilter(
        "/workspaces/workspace-test/sessions",
        `caseId=${CASE_ID}&search=failed+run`
      )
    ).toBe("/workspaces/workspace-test/sessions?search=failed+run")
  })

  it("loads one flat list and starts a fresh cursor stream when the case changes", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    mockListItems.mockImplementation((data) => {
      if (data.caseId === OTHER_CASE_ID) {
        return new Promise(() => {}) as unknown as ReturnType<
          typeof agentSessionsSearchSessions
        >
      }
      const response =
        data.caseId === CASE_ID && data.cursor == null
          ? {
              ...EMPTY_PAGE,
              items: [CASE_ITEM],
              has_more: true,
              next_cursor: "old-cursor",
            }
          : EMPTY_PAGE
      return Promise.resolve(response) as unknown as ReturnType<
        typeof agentSessionsSearchSessions
      >
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result, rerender } = renderHook(
      ({ caseId }: { caseId: string | null }) =>
        useSessions({
          filters: {
            ...DEFAULT_SESSION_FILTERS,
            statuses: ["approval_required", "error"],
          },
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          caseId,
        }),
      {
        initialProps: { caseId: CASE_ID } as { caseId: string | null },
        wrapper: createWrapper(queryClient),
      }
    )

    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    // One request for the whole list, not one per status.
    expect(mockListItems).toHaveBeenCalledTimes(1)
    expect(mockListItems).toHaveBeenCalledWith(
      expect.objectContaining({
        caseId: CASE_ID,
        status: ["approval_required", "error"],
        orderBy: "updated_at",
        sort: "desc",
      })
    )
    expect(result.current.sessions[0].statusGroup).toBe("completed")

    act(() => result.current.loadMore())
    await waitFor(() =>
      expect(mockListItems).toHaveBeenCalledWith(
        expect.objectContaining({ caseId: CASE_ID, cursor: "old-cursor" })
      )
    )

    rerender({ caseId: OTHER_CASE_ID })

    await waitFor(() => {
      const next = mockListItems.mock.calls
        .map(([data]) => data)
        .filter((data) => data.caseId === OTHER_CASE_ID)
      expect(next).toHaveLength(1)
      expect(next[0].cursor ?? null).toBeNull()
    })
    expect(result.current.sessions).toEqual([])
    expect(result.current.isLoading).toBe(true)

    rerender({ caseId: null })

    await waitFor(() => {
      const unfiltered = mockListItems.mock.calls
        .map(([data]) => data)
        .filter((data) => data.caseId == null)
      expect(unfiltered).toHaveLength(1)
      expect(unfiltered[0].cursor ?? null).toBeNull()
    })
  })

  it("loads more pages until the linked session shows up", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    const linked = { ...CASE_ITEM, id: "item-2", source_id: "agent-session-2" }
    mockListItems.mockImplementation((data) => {
      const response =
        data.cursor == null
          ? {
              items: [CASE_ITEM],
              has_more: true,
              next_cursor: "page-2",
            }
          : { ...EMPTY_PAGE, items: [linked] }
      return Promise.resolve(response) as unknown as ReturnType<
        typeof agentSessionsSearchSessions
      >
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result } = renderHook(
      () =>
        useSessions({
          filters: DEFAULT_SESSION_FILTERS,
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          initialSelectedId: "agent-session-2",
        }),
      { wrapper: createWrapper(queryClient) }
    )

    await waitFor(() => expect(result.current.sessions).toHaveLength(2))
    expect(mockListItems).toHaveBeenCalledWith(
      expect.objectContaining({ cursor: "page-2" })
    )
    expect(result.current.selectedId).toBe("agent-session-2")
  })

  it("drops a linked session the list does not hold", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    mockListItems.mockResolvedValue({ ...EMPTY_PAGE, items: [CASE_ITEM] })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result } = renderHook(
      () =>
        useSessions({
          filters: DEFAULT_SESSION_FILTERS,
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          initialSelectedId: "agent-session-2",
        }),
      { wrapper: createWrapper(queryClient) }
    )

    await waitFor(() => expect(result.current.selectedId).toBeNull())
    expect(mockListItems).toHaveBeenCalledTimes(1)
    expect(agentSessionsGetSessionVercel).not.toHaveBeenCalled()
  })

  it("resolves a linked session directly when it lies beyond the pagination cap", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    let pageNumber = 0
    mockListItems.mockImplementation(() => {
      pageNumber += 1
      return Promise.resolve({
        items: [
          {
            ...CASE_ITEM,
            id: `item-${pageNumber}`,
            source_id: `other-session-${pageNumber}`,
          },
        ],
        has_more: true,
        next_cursor: `cursor-${pageNumber}`,
      }) as unknown as ReturnType<typeof agentSessionsSearchSessions>
    })
    jest.mocked(agentSessionsGetSessionVercel).mockResolvedValue({
      id: "agent-session-old",
      workspace_id: "workspace-test",
      title: "Older triggered run",
      created_by: null,
      entity_type: "agent_preset",
      entity_id: "preset-1",
      channel_context: null,
      tools: null,
      mcp_integrations: null,
      agent_preset_id: "preset-1",
      agent_preset_version_id: null,
      harness_type: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      messages: [],
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result } = renderHook(
      () =>
        useSessions({
          filters: DEFAULT_SESSION_FILTERS,
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          initialSelectedId: "agent-session-old",
        }),
      { wrapper: createWrapper(queryClient) }
    )

    await waitFor(() =>
      expect(result.current.selectedSession?.id).toBe("agent-session-old")
    )
    expect(mockListItems).toHaveBeenCalledTimes(10)
    expect(mockListItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-9" })
    )
    expect(result.current.selectedId).toBe("agent-session-old")
    expect(result.current.selectedSession?.title).toBe("Older triggered run")
    expect(result.current.selectedSession?.created_by).toBeNull()
    expect(result.current.selectedSession?.derivedStatus).toBe("UNKNOWN")
    expect(agentSessionsGetSessionVercel).toHaveBeenCalledTimes(1)
    expect(agentSessionsGetSessionVercel).toHaveBeenCalledWith({
      sessionId: "agent-session-old",
      workspaceId: "workspace-test",
    })
  })

  it("derives pending approval state for a direct-fetched deep-linked session", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    let pageNumber = 0
    mockListItems.mockImplementation(() => {
      pageNumber += 1
      return Promise.resolve({
        items: [
          {
            ...CASE_ITEM,
            id: `item-${pageNumber}`,
            source_id: `other-session-${pageNumber}`,
          },
        ],
        has_more: true,
        next_cursor: `cursor-${pageNumber}`,
      }) as unknown as ReturnType<typeof agentSessionsSearchSessions>
    })
    jest.mocked(agentSessionsGetSessionVercel).mockResolvedValue({
      id: "agent-session-approval",
      workspace_id: "workspace-test",
      title: "Approval waiting run",
      created_by: null,
      entity_type: "agent_preset",
      entity_id: "preset-1",
      channel_context: null,
      tools: null,
      mcp_integrations: null,
      agent_preset_id: "preset-1",
      agent_preset_version_id: null,
      harness_type: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      messages: [
        {
          id: "msg-1",
          role: "assistant",
          parts: [
            {
              type: "data-approval-request",
              data: [
                {
                  tool_call_id: "call-1",
                  tool_name: "delete_user",
                  args: {},
                  status: "pending",
                },
              ],
            },
          ],
        } as never,
      ],
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result } = renderHook(
      () =>
        useSessions({
          filters: DEFAULT_SESSION_FILTERS,
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          initialSelectedId: "agent-session-approval",
        }),
      { wrapper: createWrapper(queryClient) }
    )

    await waitFor(() =>
      expect(result.current.selectedSession?.id).toBe("agent-session-approval")
    )
    expect(mockListItems).toHaveBeenCalledTimes(10)
    expect(mockListItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-9" })
    )
    expect(result.current.selectedSession?.pendingApprovalCount).toBe(1)
    expect(result.current.selectedSession?.derivedStatus).toBe(
      "PENDING_APPROVAL"
    )
    expect(result.current.selectedSession?.statusGroup).toBe(
      "approval_required"
    )
    expect(result.current.selectedSession?.statusLabel).toBe(
      "Pending approvals"
    )
  })

  it("drops a linked session beyond the pagination cap when direct lookup fails", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    let pageNumber = 0
    mockListItems.mockImplementation(() => {
      pageNumber += 1
      return Promise.resolve({
        items: [
          {
            ...CASE_ITEM,
            id: `item-${pageNumber}`,
            source_id: `other-session-${pageNumber}`,
          },
        ],
        has_more: true,
        next_cursor: `cursor-${pageNumber}`,
      }) as unknown as ReturnType<typeof agentSessionsSearchSessions>
    })
    jest
      .mocked(agentSessionsGetSessionVercel)
      .mockRejectedValue(Object.assign(new Error("Not found"), { status: 404 }))
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result } = renderHook(
      () =>
        useSessions({
          filters: DEFAULT_SESSION_FILTERS,
          ...DEFAULT_SESSION_SORT,
          autoRefresh: false,
          initialSelectedId: "missing-session",
        }),
      { wrapper: createWrapper(queryClient) }
    )

    await waitFor(() => expect(result.current.selectedId).toBeNull())
    expect(mockListItems).toHaveBeenCalledTimes(10)
    expect(mockListItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-9" })
    )
    expect(result.current.selectedSession).toBeNull()
    expect(agentSessionsGetSessionVercel).toHaveBeenCalledTimes(1)
    expect(agentSessionsGetSessionVercel).toHaveBeenCalledWith({
      sessionId: "missing-session",
      workspaceId: "workspace-test",
    })
  })

  it("shows a clearable case filter", () => {
    const onClearCaseFilter = jest.fn()

    render(
      <SessionsHeader
        filters={DEFAULT_SESSION_FILTERS}
        onFiltersChange={jest.fn()}
        orderBy="updated_at"
        sort="desc"
        onSortChange={jest.fn()}
        columns={SESSION_COLUMN_IDS}
        onToggleColumn={jest.fn()}
        caseId={CASE_ID}
        onClearCaseFilter={onClearCaseFilter}
      />,
      { wrapper: createWrapper(new QueryClient()) }
    )

    expect(screen.getByText("Filtered by case")).toBeInTheDocument()
    expect(screen.getByText(CASE_ID.slice(0, 8))).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Clear case filter" }))
    expect(onClearCaseFilter).toHaveBeenCalledTimes(1)
  })

  it("loads a case's sessions in one request per page", async () => {
    const mockListItems = jest.mocked(agentSessionsSearchSessions)
    mockListItems.mockImplementation((data) => {
      const response = data.cursor
        ? { ...EMPTY_PAGE, items: [{ ...CASE_ITEM, id: "session-item-2" }] }
        : {
            items: [CASE_ITEM],
            has_more: true,
            next_cursor: "next-cursor",
          }
      return Promise.resolve(response) as unknown as ReturnType<
        typeof agentSessionsSearchSessions
      >
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { result, rerender } = renderHook(
      ({ enabled }: { enabled: boolean }) =>
        useCaseAgentSessions({
          caseId: CASE_ID,
          workspaceId: "workspace-test",
          enabled,
        }),
      {
        initialProps: { enabled: false },
        wrapper: createWrapper(queryClient),
      }
    )
    expect(mockListItems).not.toHaveBeenCalled()

    rerender({ enabled: true })
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    expect(mockListItems).toHaveBeenCalledTimes(1)
    expect(mockListItems.mock.calls[0][0]).toEqual(
      expect.objectContaining({ caseId: CASE_ID, cursor: null })
    )
    expect(mockListItems.mock.calls[0][0].status ?? null).toBeNull()
    expect(result.current.hasMore).toBe(true)

    act(() => result.current.loadMore())
    await waitFor(() => expect(result.current.sessions).toHaveLength(2))
    expect(mockListItems).toHaveBeenCalledTimes(2)
    expect(mockListItems).toHaveBeenLastCalledWith(
      expect.objectContaining({ caseId: CASE_ID, cursor: "next-cursor" })
    )
    expect(result.current.hasMore).toBe(false)
  })

  it("lists a case's sessions and mounts only the selected transcript", async () => {
    jest.mocked(agentSessionsSearchSessions).mockResolvedValue({
      ...EMPTY_PAGE,
      items: [
        {
          ...CASE_ITEM,
          metadata: {
            tools: ["core__cases__create_comment", "core__cases__get_case"],
            mcp_integrations: [],
          },
        },
        {
          ...CASE_ITEM,
          id: "session-item-2",
          source_id: "agent-session-2",
          title: "Older run",
        },
      ],
    } as never)
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    render(
      <CaseAgentSessionsPanel caseId={CASE_ID} workspaceId="workspace-test" />,
      { wrapper: createWrapper(queryClient) }
    )

    // The newest session is selected until the user picks another.
    const newest = await screen.findByRole("button", { name: /Case run/ })
    expect(newest).toHaveAttribute("aria-current", "true")
    expect(screen.getAllByTestId("transcript")).toHaveLength(1)
    expect(screen.getByTestId("transcript")).toHaveTextContent(
      "agent-session-1"
    )

    // One icon per tool namespace, and the selected session's outline.
    expect(screen.getAllByRole("img", { name: "core.cases" })).toHaveLength(1)
    expect(
      screen.getByRole("button", { name: /Prompt of agent-session-1/ })
    ).toBeInTheDocument()

    const older = screen.getByRole("button", { name: /Older run/ })
    fireEvent.click(older)
    expect(older).toHaveAttribute("aria-current", "true")
    expect(newest).not.toHaveAttribute("aria-current")
    expect(screen.getAllByTestId("transcript")).toHaveLength(1)
    expect(screen.getByTestId("transcript")).toHaveTextContent(
      "agent-session-2"
    )
    expect(
      screen.queryByRole("button", { name: /Prompt of agent-session-1/ })
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: /Prompt of agent-session-2/ })
    ).toBeInTheDocument()

    // The chevron collapses the selected session's outline.
    fireEvent.click(screen.getByRole("button", { name: "Collapse session" }))
    expect(
      screen.queryByRole("button", { name: /Prompt of agent-session-2/ })
    ).not.toBeInTheDocument()
  })

  it("does not request sessions without the scope", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    mockUseScopeCheck.mockReturnValue(false)
    const { unmount } = render(
      <CaseAgentSessionsPanel caseId={CASE_ID} workspaceId="workspace-test" />,
      { wrapper: createWrapper(queryClient) }
    )
    expect(screen.getByRole("status")).toHaveTextContent(/cannot view/)
    expect(agentSessionsSearchSessions).not.toHaveBeenCalled()
    unmount()
  })

  it("centers the empty state when the case has no agent sessions", async () => {
    ;(agentSessionsSearchSessions as jest.Mock).mockResolvedValueOnce({
      items: [],
    } as never)
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    render(
      <CaseAgentSessionsPanel caseId={CASE_ID} workspaceId="workspace-test" />,
      { wrapper: createWrapper(queryClient) }
    )

    const status = await screen.findByRole("status")
    expect(status).toHaveTextContent("No agent sessions yet")
    expect(status).toHaveTextContent(
      "Agent sessions linked to this case appear here."
    )
    expect(status.querySelector("[data-fill-page]")).toBeInTheDocument()
    expect(status.querySelector('[data-slot="empty"]')).toBeInTheDocument()
  })

  it("lists the case's sessions without case add-ons", async () => {
    mockCaseAddonsEnabled = false
    render(
      <CaseAgentSessionsPanel caseId={CASE_ID} workspaceId="workspace-test" />,
      { wrapper: createWrapper(new QueryClient()) }
    )

    await waitFor(() =>
      expect(agentSessionsSearchSessions).toHaveBeenCalledWith(
        expect.objectContaining({ caseId: CASE_ID })
      )
    )
    expect(screen.queryByText(/Enterprise/)).not.toBeInTheDocument()
  })
})
