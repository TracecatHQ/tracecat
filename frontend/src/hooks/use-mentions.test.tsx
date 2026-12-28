import { renderHook } from "@testing-library/react"
import { useMentionSuggestions } from "@/hooks/use-mentions"

const mockUseAgentPresets = jest.fn()
const mockUseWorkspaceMembers = jest.fn()
const mockHasEntitlement = jest.fn()

beforeEach(() => {
  mockUseWorkspaceMembers.mockReturnValue({ members: undefined })
  mockHasEntitlement.mockReturnValue(true)
})

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: (...args: unknown[]) => mockUseAgentPresets(...args),
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: (...args: unknown[]) => mockUseWorkspaceMembers(...args),
}))
jest.mock("@/hooks/use-comment-workflows", () => ({
  useCommentWorkflows: () => ({ items: [], isLoading: false }),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => mockHasEntitlement(),
    hasEntitlementData: true,
  }),
}))

describe("agent mention opt-in", () => {
  it("requests only chat-enabled agents and excludes disabled or legacy data", () => {
    mockUseAgentPresets.mockReturnValue({
      presets: [
        {
          id: "enabled",
          name: "Enabled agent",
          slug: "enabled",
          use_in_chat: true,
        },
        {
          id: "disabled",
          name: "Disabled agent",
          slug: "disabled",
          use_in_chat: false,
        },
        { id: "legacy", name: "Legacy agent", slug: "legacy" },
      ],
    })
    const { result, rerender } = renderHook(
      ({ query }) =>
        useMentionSuggestions({
          workspaceId: "workspace-1",
          activeMention: { kind: "agent", query },
          agents: { entitlements: [] },
        }),
      { initialProps: { query: "" } }
    )

    expect(mockUseAgentPresets).toHaveBeenCalledWith("workspace-1", {
      enabled: true,
      useInChat: true,
    })
    expect(result.current.sections[0].items.map((item) => item.id)).toEqual([
      "enabled",
    ])
    rerender({ query: "disabled" })
    expect(result.current.sections).toEqual([])
    rerender({ query: "enabled" })
    expect(result.current.sections[0].items.map((item) => item.id)).toEqual([
      "enabled",
    ])
  })

  it("removes an agent from suggestions when chat visibility is disabled", () => {
    mockUseAgentPresets.mockReturnValue({
      presets: [{ id: "agent", name: "Test", slug: "test", use_in_chat: true }],
    })
    const { result, rerender } = renderHook(() =>
      useMentionSuggestions({
        workspaceId: "workspace-1",
        activeMention: { kind: "agent", query: "" },
        agents: { entitlements: [] },
      })
    )
    expect(result.current.sections[0].items).toHaveLength(1)
    mockUseAgentPresets.mockReturnValue({
      presets: [
        { id: "agent", name: "Test", slug: "test", use_in_chat: false },
      ],
    })
    rerender()
    expect(result.current.sections).toEqual([])
  })
})

describe("people mentions", () => {
  const members = [
    {
      user_id: "user-1",
      first_name: "Synthetic [L3]",
      last_name: "Analyst",
      email: "first@example.com",
    },
    {
      user_id: "user-2",
      first_name: null,
      last_name: null,
      email: "second@example.com",
    },
  ]
  const presets = [
    { id: "agent", name: "Triage", slug: "triage", use_in_chat: true },
  ]

  function renderSuggestions(query: string, offersUsers = true) {
    return renderHook(() =>
      useMentionSuggestions({
        workspaceId: "workspace-1",
        activeMention: { kind: "agent", query },
        users: offersUsers ? { entitlements: [] } : undefined,
        agents: { entitlements: ["agent_addons"] },
      })
    ).result.current
  }

  it("lists people before agents and matches name or email", () => {
    mockUseWorkspaceMembers.mockReturnValue({ members })
    mockUseAgentPresets.mockReturnValue({ presets })

    const all = renderSuggestions("")
    expect(all.sections.map((section) => section.label)).toEqual([
      "People",
      "Agents",
    ])
    // Brackets would end the mention token early.
    expect(all.sections[0].items[0]).toEqual({
      id: "user-1",
      kind: "user",
      label: "Synthetic L3 Analyst",
      hint: "first@example.com",
    })
    const byEmail = renderSuggestions("second@")
    expect(byEmail.sections.flatMap((section) => section.items)).toEqual([
      expect.objectContaining({ id: "user-2", label: "second" }),
    ])
  })

  it("lists people and keeps the agent lock when agents are not entitled", () => {
    mockHasEntitlement.mockReturnValue(false)
    mockUseWorkspaceMembers.mockReturnValue({ members })
    mockUseAgentPresets.mockReturnValue({ presets })

    const result = renderSuggestions("")

    expect(result.sections.map((section) => section.section)).toEqual(["users"])
    expect(result.locked).toBe(false)
    expect(result.agentsLocked).toBe(true)
  })

  it("still lists agents when the members request fails", () => {
    mockUseWorkspaceMembers.mockReturnValue({ membersError: new Error("no") })
    mockUseAgentPresets.mockReturnValue({ presets })

    const result = renderSuggestions("")

    expect(result.sections.map((section) => section.section)).toEqual([
      "agents",
    ])
    expect(result.hasError).toBe(false)
    expect(renderSuggestions("nobody").hasError).toBe(true)
  })

  it("offers no rows to pick until both lists have loaded", () => {
    mockUseWorkspaceMembers.mockReturnValue({ members })
    mockUseAgentPresets.mockReturnValue({ presetsIsLoading: true })

    const { isLoading, sections } = renderSuggestions("")

    expect(isLoading).toBe(true)
    expect(sections).toEqual([])
  })

  it("does not load members on a surface without people mentions", () => {
    mockUseAgentPresets.mockReturnValue({ presets })

    expect(renderSuggestions("", false).users).toBe("unavailable")
    expect(mockUseWorkspaceMembers).toHaveBeenLastCalledWith("workspace-1", {
      enabled: false,
    })
  })
})
