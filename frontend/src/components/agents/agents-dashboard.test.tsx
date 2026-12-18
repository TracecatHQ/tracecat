import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  type AgentChannelWorkspaceRouteRead,
  type AgentPresetReadMinimal,
  agentFoldersGetFolder,
  type ChannelBotListingFailure,
} from "@/client"
import { CancelablePromise } from "@/client/core/CancelablePromise"
import { AgentsDashboard } from "@/components/agents/agents-dashboard"
import {
  api,
  apiError,
  platformSlackBot,
  routePage,
  serveBots,
  slackBot,
  workspaceRoute,
} from "@/components/agents/external-channels/channel-bot-fixtures"
import { OpenAIIcon } from "@/components/icons"
import { QueryClient, QueryClientProvider } from "@/lib/query"

const mockHasEntitlement = jest.fn<boolean, [string]>(() => false)
const mockSearchParams = { current: new URLSearchParams() }

const mockUseAgentPresets = jest.fn()
const mockUseAgentDirectoryItems = jest.fn()
const mockUseAgentTagCatalog = jest.fn()
const mockUseAgentFolders = jest.fn()
const mockUseWorkspaceDetails = jest.fn()
const mockUseAgentPreset = jest.fn()
const mockSetDefaultAgent = jest.fn()
const mockUpdateAgentPreset = jest.fn()
const mockUseScopeCheck = jest.fn<boolean, [string]>(() => true)
const mockPush = jest.fn()
const mockReplace = jest.fn()
const mockUseWorkflowReferences = jest.fn()
const mockUseListMcpIntegrations = jest.fn()

// Presets are unmanaged unless a test marks one as managed by Tracecat.
const mockManagedPresetIds = { current: new Set<string>() }
// Built-in readiness is covered in the skills dashboard test.
jest.mock("@/components/onboarding/builtin-readiness-badge", () => ({
  BuiltinReadinessBadge: () => null,
}))
jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    managedResources: [],
    detachedCopies: [],
    isLoading: false,
    isManaged: (resourceType: string, id?: string | null) =>
      resourceType === "agent_preset" &&
      Boolean(id) &&
      mockManagedPresetIds.current.has(id ?? ""),
    getManaged: () => undefined,
    getDetachedCopy: () => undefined,
  }),
}))
jest.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
  CodeBlockCopyButton: () => null,
}))

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  agentFoldersGetFolder: jest.fn(),
  agentChannelBotsListBots: jest.fn(),
  agentChannelBotsListPlatformApps: jest.fn(),
  agentChannelBotsListBotRoutes: jest.fn(),
  agentChannelBotsListWorkspaceRoutes: jest.fn(),
  agentChannelBotsListBotChannels: jest.fn(),
  agentChannelBotsListBotRoutableChannels: jest.fn(),
  agentPresetsListAgentPresets: jest.fn(),
}))

jest.mock("@/lib/hooks", () => ({
  ...jest.requireActual("@/lib/hooks"),
  useListMcpIntegrations: (...args: unknown[]) =>
    mockUseListMcpIntegrations(...args),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => mockUseWorkspaceDetails(),
}))

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  useSearchParams: () => mockSearchParams.current,
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockUseScopeCheck(scope),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) => mockHasEntitlement(key),
    isLoading: false,
    hasEntitlementData: true,
  }),
}))

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: (...args: unknown[]) => mockUseAgentPresets(...args),
  useAgentPresetWorkflowReferences: (...args: unknown[]) =>
    mockUseWorkflowReferences(...args),
  useAgentDirectoryItems: (...args: unknown[]) =>
    mockUseAgentDirectoryItems(...args),
  useAgentTagCatalog: (...args: unknown[]) => mockUseAgentTagCatalog(...args),
  useAgentFolders: (...args: unknown[]) => mockUseAgentFolders(...args),
  useAgentPreset: (...args: unknown[]) => mockUseAgentPreset(...args),
  useSetDefaultAgent: () => ({
    setDefaultAgent: mockSetDefaultAgent,
    isSettingDefaultAgent: false,
  }),
  useUpdateAgentPreset: () => ({
    updateAgentPreset: mockUpdateAgentPreset,
    updateAgentPresetIsPending: false,
  }),
  useCreateAgentPreset: () => ({
    createAgentPreset: jest.fn(),
    createAgentPresetIsPending: false,
  }),
  useDeleteAgentPreset: () => ({
    deleteAgentPreset: jest.fn(),
    deleteAgentPresetIsPending: false,
  }),
  useMoveAgentPreset: () => ({
    moveAgentPreset: jest.fn(),
    moveAgentPresetIsPending: false,
  }),
}))

const PRESET = {
  id: "preset-1",
  name: "Legacy preset",
  slug: "legacy-preset",
  description: null,
  use_in_chat: false,
  model_provider: "openai",
  model_name: "gpt-test",
  tool_summary: { tool_count: 0, namespaces: [], mcp_slugs: [] },
  folder_id: "folder-1",
  tags: [{ id: "tag-1", name: "legacy", ref: "legacy", color: "#000" }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

function renderDashboard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <AgentsDashboard />
    </QueryClientProvider>
  )
}

function lastOptions(mock: jest.Mock): { enabled?: boolean } | undefined {
  const call = mock.mock.calls.at(-1)
  return call?.at(-1) as { enabled?: boolean } | undefined
}

describe("AgentsDashboard entitlement split", () => {
  beforeEach(() => {
    mockUseWorkspaceDetails.mockReturnValue({ workspace: { settings: {} } })
    mockUseAgentPreset.mockReturnValue({ preset: PRESET })
    mockSetDefaultAgent.mockClear()
    mockUpdateAgentPreset.mockReset()
    mockUpdateAgentPreset.mockResolvedValue(PRESET)
    mockUseScopeCheck.mockReset()
    mockUseScopeCheck.mockReturnValue(true)
    mockPush.mockClear()
    jest.mocked(agentFoldersGetFolder).mockReset()
    mockHasEntitlement.mockReset()
    mockHasEntitlement.mockReturnValue(false)
    mockSearchParams.current = new URLSearchParams()
    mockManagedPresetIds.current = new Set()
    mockUseAgentPresets.mockReset()
    mockUseAgentPresets.mockReturnValue({
      presets: [PRESET],
      presetsIsLoading: false,
      presetsError: null,
    })
    mockUseAgentDirectoryItems.mockReset()
    mockUseAgentDirectoryItems.mockReturnValue({
      directoryItems: [],
      directoryItemsIsLoading: false,
      directoryItemsError: null,
    })
    mockUseAgentTagCatalog.mockReset()
    mockUseAgentTagCatalog.mockReturnValue({
      agentTags: [],
      agentTagsIsLoading: false,
    })
    mockUseAgentFolders.mockReset()
    mockUseAgentFolders.mockReturnValue({
      folders: [],
      foldersIsLoading: false,
    })
    mockUseListMcpIntegrations.mockReset()
    mockUseListMcpIntegrations.mockReturnValue({ mcpIntegrations: undefined })
    mockReplace.mockClear()
    mockUseWorkflowReferences.mockReset()
    mockUseWorkflowReferences.mockReturnValue({ workflowReferences: [] })
    jest.clearAllMocks()
    serveBots([])
  })

  describe.each(["list", "folders"] as const)("%s row details", (view) => {
    function renderPreset(summary: AgentPresetReadMinimal["tool_summary"]) {
      mockHasEntitlement.mockReturnValue(true)
      mockSearchParams.current = new URLSearchParams(`view=${view}`)
      const preset = { ...PRESET, tool_summary: summary }
      mockUseAgentPresets.mockReturnValue({
        presets: [preset],
        presetsIsLoading: false,
        presetsError: null,
      })
      mockUseAgentDirectoryItems.mockReturnValue({
        directoryItems: [{ ...preset, type: "preset" }],
        directoryItemsIsLoading: false,
        directoryItemsError: null,
      })
      return renderDashboard()
    }

    it("shows unique sources, MCP integrations, and a model with its provider icon", async () => {
      renderPreset({
        tool_count: 4,
        namespaces: [
          "tools.slack",
          "tools.slack_sdk",
          "tools.slack_blocks",
          "tools.jira",
        ],
        mcp_slugs: ["runreveal"],
      })
      expect(
        screen.getByText(PRESET.name).closest('[class~="group/item"]')
      ).toHaveClass("pr-4")
      const sources = within(screen.getByTestId("tool-sources"))
      const slack = sources.getByRole("img", {
        name: "tools.slack, tools.slack_sdk, tools.slack_blocks",
      })
      expect(
        sources.queryByLabelText("tools.slack_sdk")
      ).not.toBeInTheDocument()
      expect(
        sources.queryByLabelText("tools.slack_blocks")
      ).not.toBeInTheDocument()
      expect(sources.getByLabelText("tools.jira")).toBeInTheDocument()
      expect(sources.getByRole("separator")).toHaveAttribute(
        "aria-orientation",
        "vertical"
      )
      const mcp = sources.getByLabelText("runreveal")
      expect(mcp.querySelector("svg")).toBeInTheDocument()
      expect(slack.firstElementChild).toHaveClass("size-5", "rounded", "border")
      const model = screen.getByText(PRESET.model_name)
      const expectedIcon = render(<OpenAIIcon />)
      const expectedPath = expectedIcon.container
        .querySelector("path")
        ?.getAttribute("d")
      expect(expectedPath).toBeTruthy()
      expect(model.querySelector("svg path")).toHaveAttribute("d", expectedPath)
      expectedIcon.unmount()
      expect(model.firstElementChild).toHaveClass("rounded-none")
      expect(model.firstElementChild).toHaveClass(
        "size-3",
        "bg-transparent",
        "p-0"
      )
      expect(screen.queryByText(PRESET.model_provider)).not.toBeInTheDocument()

      await userEvent.hover(sources.getByText("4 tools + 1 MCP"))
      await new Promise((resolve) => setTimeout(resolve, 1000))
      expect(screen.queryByRole("tooltip")).not.toBeInTheDocument()
    })

    it.each([
      ["registry only", 3, [], "3 tools"],
      ["registry and remote MCP", 3, ["remote"], "7 tools"],
      ["only remote MCP", 0, ["remote"], "4 tools"],
      ["a single remote MCP tool", 0, ["single"], "1 tool"],
      ["only stdio MCP", 0, ["stdio-a"], "1 stdio MCP"],
      ["registry and stdio MCP", 1, ["stdio-a"], "1 tool + 1 stdio MCP"],
      ["several stdio MCP", 1, ["stdio-a", "stdio-b"], "1 tool + 2 stdio MCP"],
      ["remote MCP without tools", 3, ["empty"], "3 tools + 1 MCP"],
      ["remote MCP never discovered", 0, ["undiscovered"], "1 MCP"],
      ["an integration that is not loaded", 2, ["missing"], "2 tools + 1 MCP"],
      [
        "every kind at once",
        1,
        ["remote", "empty", "stdio-a"],
        "5 tools + 1 MCP + 1 stdio MCP",
      ],
    ])("counts tools for %s", (_name, toolCount, mcpSlugs, label) => {
      const tool = (name: string, extra = {}) => ({ name, ...extra })
      mockUseListMcpIntegrations.mockReturnValue({
        mcpIntegrations: [
          {
            slug: "remote",
            server_type: "http",
            tools: [
              tool("a"),
              tool("b"),
              tool("c"),
              tool("d"),
              tool("off", { enabled: false }),
              tool("gone", { status: "missing" }),
            ],
          },
          { slug: "single", server_type: "http", tools: [tool("a")] },
          { slug: "empty", server_type: "http", tools: [] },
          { slug: "undiscovered", server_type: "http", tools: null },
          { slug: "stdio-a", server_type: "stdio", tools: null },
          { slug: "stdio-b", server_type: "stdio", tools: [tool("a")] },
        ],
      })
      renderPreset({
        tool_count: toolCount,
        namespaces: toolCount > 0 ? ["tools.slack"] : [],
        mcp_slugs: mcpSlugs,
      })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getByText(label)).toBeInTheDocument()
      expect(sources.queryAllByRole("separator")).toHaveLength(
        toolCount > 0 && mcpSlugs.length > 0 ? 1 : 0
      )
    })

    it("loads MCP integrations for the filter even when no preset uses one", () => {
      renderPreset({
        tool_count: 1,
        namespaces: ["tools.slack"],
        mcp_slugs: [],
      })
      expect(lastOptions(mockUseListMcpIntegrations)?.enabled).toBe(true)
    })

    it("does not load MCP integrations without the integration read scope", () => {
      mockUseScopeCheck.mockImplementation(
        (scope) => scope !== "integration:read"
      )
      renderPreset({ tool_count: 1, namespaces: [], mcp_slugs: ["remote"] })
      expect(lastOptions(mockUseListMcpIntegrations)?.enabled).toBe(false)
    })

    it("ignores cached MCP integrations without the integration read scope", () => {
      mockUseScopeCheck.mockImplementation(
        (scope) => scope !== "integration:read"
      )
      // A disabled query still returns data cached while the scope was held.
      mockUseListMcpIntegrations.mockReturnValue({
        mcpIntegrations: [
          {
            slug: "remote",
            server_type: "http",
            tools: [{ name: "a" }, { name: "b" }],
          },
        ],
      })
      renderPreset({
        tool_count: 3,
        namespaces: ["tools.slack"],
        mcp_slugs: ["remote"],
      })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getByText("3 tools + 1 MCP")).toBeInTheDocument()
    })

    it("shows the provider slug in the model badge tooltip", async () => {
      renderPreset(undefined)
      await userEvent.hover(screen.getByText(PRESET.model_name))
      expect(
        await screen.findByRole("tooltip", {}, { timeout: 2000 })
      ).toHaveTextContent(PRESET.model_provider)
    })

    it.each(["tools.slack", "runreveal"])(
      "names the %s source in a tooltip",
      async (source) => {
        renderPreset({
          tool_count: 1,
          namespaces: ["tools.slack"],
          mcp_slugs: ["runreveal"],
        })
        await userEvent.hover(screen.getByLabelText(source))
        expect(
          await screen.findByRole("tooltip", {}, { timeout: 2000 })
        ).toHaveTextContent(source)
      }
    )

    it("omits the tool area for an empty summary", () => {
      renderPreset({ tool_count: 0, namespaces: [], mcp_slugs: [] })
      expect(screen.queryByTestId("tool-sources")).not.toBeInTheDocument()
      expect(screen.queryByText("0 tools")).not.toBeInTheDocument()
      expect(screen.getByText(PRESET.model_name)).toBeInTheDocument()
    })

    it("uses the singular count and omits the divider without MCP integrations", () => {
      renderPreset({
        tool_count: 1,
        namespaces: ["tools.slack"],
        mcp_slugs: [],
      })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getByText("1 tool")).toBeInTheDocument()
      expect(sources.queryByRole("separator")).not.toBeInTheDocument()
    })

    it("shows MCP-only presets without a registry tool count or divider", () => {
      renderPreset({ tool_count: 0, namespaces: [], mcp_slugs: ["runreveal"] })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getByLabelText("runreveal")).toBeInTheDocument()
      expect(sources.queryByText(/0 tools/)).not.toBeInTheDocument()
      expect(sources.queryByRole("separator")).not.toBeInTheDocument()
    })

    it.each([
      ["custom.first", "custom.second"],
      ["tools.unregistered_a", "tools.unregistered_b", "tools.unregistered_c"],
      ["ai", "ai.skill"],
    ])("preserves namespaces sharing one icon: %s", async (...namespaces) => {
      renderPreset({
        tool_count: 2,
        namespaces,
        mcp_slugs: [],
      })
      const tile = screen.getByRole("img", {
        name: namespaces.join(", "),
      })
      expect(
        within(screen.getByTestId("tool-sources")).getAllByRole("img")
      ).toHaveLength(1)
      expect(tile.closest("button")?.textContent).toContain("2 tools")
      expect(tile.closest("button")).toHaveAccessibleName(
        expect.stringContaining(namespaces.join(", "))
      )
      await userEvent.click(tile)
      expect(mockPush).toHaveBeenCalledWith(expect.stringContaining(PRESET.id))
    })

    it("handles an undefined summary", () => {
      renderPreset(undefined)
      expect(screen.queryByTestId("tool-sources")).not.toBeInTheDocument()
      expect(screen.getByText(PRESET.model_name)).toBeInTheDocument()
    })

    it.each([8, 9])("caps exactly %i distinct sources", async (count) => {
      const namespaces = [
        "tools.slack",
        "tools.jira",
        "tools.github",
        "tools.notion",
        "tools.linear",
        "tools.sentry",
        "tools.exa",
        "tools.wiz",
        "tools.datadog",
      ].slice(0, count)
      renderPreset({ tool_count: count, namespaces, mcp_slugs: [] })
      if (count === 8) {
        expect(screen.queryByText(/^\+\d+$/)).not.toBeInTheDocument()
      } else {
        await userEvent.hover(screen.getByText("+1"))
        expect(
          await screen.findByRole("tooltip", {}, { timeout: 2000 })
        ).toHaveTextContent("tools.datadog")
      }
    })

    it("caps MCP integrations at eight and the overflow tooltip at ten", async () => {
      const slugs = Array.from(
        { length: 20 },
        (_, index) => `synthetic-mcp-${String(index).padStart(2, "0")}`
      )
      renderPreset({ tool_count: 0, namespaces: [], mcp_slugs: slugs })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getAllByRole("img")).toHaveLength(8)
      expect(sources.queryByLabelText(slugs[8])).not.toBeInTheDocument()
      await userEvent.hover(sources.getByText("+12"))
      const tooltip = await screen.findByRole("tooltip", {}, { timeout: 2000 })
      expect(within(tooltip).getAllByRole("listitem")).toHaveLength(10)
      expect(tooltip).toHaveTextContent(slugs[8])
      expect(tooltip).toHaveTextContent("and 2 more")
    })

    it("caps registry tiles at eight after deduplication", () => {
      renderPreset({
        tool_count: 12,
        namespaces: [
          "tools.slack",
          "tools.slack_sdk",
          "tools.slack_blocks",
          "tools.jira",
          "tools.github",
          "tools.notion",
          "tools.linear",
          "tools.sentry",
          "tools.exa",
          "tools.wiz",
          "tools.datadog",
          "tools.snowflake",
        ],
        mcp_slugs: ["runreveal"],
      })
      const sources = within(screen.getByTestId("tool-sources"))
      expect(sources.getByText("+2")).toBeInTheDocument()
      expect(sources.getByLabelText("tools.wiz")).toBeInTheDocument()
      expect(sources.queryByLabelText("tools.datadog")).not.toBeInTheDocument()
      expect(
        sources.queryByLabelText("tools.snowflake")
      ).not.toBeInTheDocument()
      expect(sources.getByLabelText("runreveal")).toBeInTheDocument()
    })
  })

  it("renders a flat catalog without folder/tag queries when unentitled", () => {
    mockSearchParams.current = new URLSearchParams("view=folders&path=/legacy/")

    renderDashboard()

    expect(lastOptions(mockUseAgentPresets)?.enabled).toBe(true)
    expect(lastOptions(mockUseAgentDirectoryItems)?.enabled).toBe(false)
    expect(lastOptions(mockUseAgentTagCatalog)?.enabled).toBe(false)
    expect(lastOptions(mockUseAgentFolders)?.enabled).toBe(false)

    expect(screen.getByText("Legacy preset")).toBeInTheDocument()
    expect(screen.queryByText("legacy")).not.toBeInTheDocument()
    expect(screen.queryByText("View")).not.toBeInTheDocument()
  })

  it("uses the folder directory and tag catalog when entitled", () => {
    mockHasEntitlement.mockImplementation((key) => key === "agent_addons")
    mockSearchParams.current = new URLSearchParams("view=folders")

    renderDashboard()

    expect(lastOptions(mockUseAgentDirectoryItems)?.enabled).toBe(true)
    expect(lastOptions(mockUseAgentTagCatalog)?.enabled).toBe(true)
    expect(screen.getByText("View")).toBeInTheDocument()
  })

  it("sets the default through the context menu without opening the agent", async () => {
    renderDashboard()
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Make default" })
    )
    expect(mockSetDefaultAgent).toHaveBeenCalledWith(PRESET.id)
    expect(mockPush).not.toHaveBeenCalled()
  })

  it("hides Make default without workspace update permission", () => {
    mockUseScopeCheck.mockImplementation(
      (scope) => scope !== "workspace:update"
    )
    renderDashboard()
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    expect(
      screen.queryByRole("menuitem", { name: "Make default" })
    ).not.toBeInTheDocument()
  })

  it.each([false, true])(
    "toggles chat visibility from %s without navigation",
    async (enabled) => {
      mockUseAgentPresets.mockReturnValue({
        presets: [{ ...PRESET, use_in_chat: enabled }],
        presetsIsLoading: false,
        presetsError: null,
      })
      renderDashboard()
      fireEvent.contextMenu(screen.getByText(PRESET.name))
      const toggle = await screen.findByRole("menuitemcheckbox", {
        name: "Use in chat",
      })
      expect(toggle).toHaveAttribute("aria-checked", String(enabled))
      await userEvent.click(toggle)
      expect(mockUpdateAgentPreset).toHaveBeenCalledWith({
        presetId: PRESET.id,
        use_in_chat: !enabled,
      })
      expect(mockPush).not.toHaveBeenCalled()
    }
  )

  it("hides the chat toggle without agent update permission", () => {
    mockUseScopeCheck.mockImplementation((scope) => scope !== "agent:update")
    renderDashboard()
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    expect(
      screen.queryByRole("menuitemcheckbox", { name: "Use in chat" })
    ).not.toBeInTheDocument()
  })

  it("hides update and delete actions for a managed preset", async () => {
    mockManagedPresetIds.current = new Set([PRESET.id])
    renderDashboard()
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    await screen.findByRole("menuitem", { name: "Make default" })
    expect(
      screen.queryByRole("menuitemcheckbox", { name: "Use in chat" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("menuitem", { name: "Delete" })
    ).not.toBeInTheDocument()
  })

  it("reflects chat visibility in the folder view", async () => {
    mockHasEntitlement.mockReturnValue(true)
    mockSearchParams.current = new URLSearchParams("view=folders")
    mockUseAgentDirectoryItems.mockReturnValue({
      directoryItems: [{ ...PRESET, type: "preset", use_in_chat: true }],
      directoryItemsIsLoading: false,
      directoryItemsError: null,
    })
    renderDashboard()
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    const toggle = await screen.findByRole("menuitemcheckbox", {
      name: "Use in chat",
    })
    expect(toggle).toHaveAttribute("aria-checked", "true")
    await userEvent.click(toggle)
    expect(mockUpdateAgentPreset).toHaveBeenCalledWith({
      presetId: PRESET.id,
      use_in_chat: false,
    })
  })

  it("marks the default row and links the header badge to the preset", () => {
    mockUseWorkspaceDetails.mockReturnValue({
      workspace: { default_agent_preset_id: PRESET.id },
    })
    renderDashboard()
    expect(screen.getByText("Default")).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: `Default agent: ${PRESET.name}` })
    ).toHaveAttribute("href", `/workspaces/workspace-1/agents/${PRESET.id}`)
    fireEvent.contextMenu(screen.getByText(PRESET.name))
    expect(
      screen.getByRole("menuitem", { name: "Make default" })
    ).toHaveAttribute("data-disabled")
    expect(agentFoldersGetFolder).not.toHaveBeenCalled()
  })

  it("previews the default outside the current folder, including description and folder", async () => {
    mockHasEntitlement.mockReturnValue(true)
    mockSearchParams.current = new URLSearchParams("view=folders")
    mockUseWorkspaceDetails.mockReturnValue({
      workspace: { default_agent_preset_id: PRESET.id },
    })
    mockUseAgentPreset.mockReturnValue({
      preset: { ...PRESET, description: "Synthetic default agent description" },
    })
    jest.mocked(agentFoldersGetFolder).mockResolvedValue({
      id: "folder-1",
      name: "Nested",
      path: "/Parent/Nested/",
      workspace_id: "workspace-1",
      created_at: PRESET.created_at,
      updated_at: PRESET.updated_at,
    })
    renderDashboard()
    await userEvent.hover(
      screen.getByRole("link", { name: `Default agent: ${PRESET.name}` })
    )
    await waitFor(
      () => {
        expect(
          screen.getByText("Synthetic default agent description")
        ).toBeInTheDocument()
        expect(screen.getByText("/Parent/Nested/")).toBeInTheDocument()
        expect(
          screen.queryByText("Workspace default agent")
        ).not.toBeInTheDocument()
      },
      { timeout: 2000 }
    )
  })

  it("does not render a header badge when no default is configured", () => {
    renderDashboard()
    expect(
      screen.queryByRole("link", { name: /Default agent:/ })
    ).not.toBeInTheDocument()
    expect(screen.queryByText("Default")).not.toBeInTheDocument()
  })

  it("hides stale or deleted default details rather than linking to a missing preset", () => {
    mockUseWorkspaceDetails.mockReturnValue({
      workspace: { default_agent_preset_id: PRESET.id },
    })
    mockUseAgentPreset.mockReturnValue({
      preset: undefined,
      presetError: new Error("Not found"),
    })
    renderDashboard()
    expect(
      screen.queryByRole("link", { name: /Default agent:/ })
    ).not.toBeInTheDocument()
  })

  describe("workflow and MCP filters", () => {
    const TRIAGE = {
      ...PRESET,
      id: "triage",
      name: "Triage agent",
      tool_summary: { tool_count: 0, namespaces: [], mcp_slugs: ["github"] },
    }
    const ENRICH = {
      ...PRESET,
      id: "enrich",
      name: "Enrich agent",
      tool_summary: { tool_count: 0, namespaces: [], mcp_slugs: ["jira"] },
    }

    function renderCatalog(
      params = "",
      references: object = {
        workflowReferences: ["Alpha", "Beta", "Gamma"].map((title) => ({
          preset_id: "triage",
          workflow_id: `wf_${title.toLowerCase()}`,
          workflow_title: title,
        })),
      }
    ) {
      mockSearchParams.current = new URLSearchParams(params)
      mockUseAgentPresets.mockReturnValue({
        presets: [TRIAGE, ENRICH],
        presetsIsLoading: false,
        presetsError: null,
      })
      mockUseWorkflowReferences.mockReturnValue(references)
      return renderDashboard()
    }

    const REFERENCES_LOADING = {
      workflowReferences: undefined,
      workflowReferencesIsLoading: true,
      workflowReferencesError: null,
    }

    it("shows workflow badges and folds overflow into +N", async () => {
      renderCatalog()
      const badges = within(screen.getByTestId("workflow-badges"))
      expect(badges.getByText("Alpha")).toBeInTheDocument()
      expect(badges.getByText("Beta")).toBeInTheDocument()
      expect(badges.queryByText("Gamma")).not.toBeInTheDocument()
      await userEvent.hover(badges.getByText("+1"))
      expect(await screen.findByRole("tooltip")).toHaveTextContent("Gamma")
      expect(screen.getAllByTestId("workflow-badges")).toHaveLength(1)
    })

    it("caps the workflow overflow tooltip at ten names", async () => {
      renderCatalog("", {
        workflowReferences: Array.from({ length: 15 }, (_, index) => ({
          preset_id: "triage",
          workflow_id: `wf_${index}`,
          workflow_title: `Workflow ${String(index).padStart(2, "0")}`,
        })),
      })
      await userEvent.hover(screen.getByText("+13"))
      const tooltip = await screen.findByRole("tooltip")
      expect(within(tooltip).getAllByRole("listitem")).toHaveLength(10)
      expect(tooltip).toHaveTextContent("and 3 more")
    })

    it.each([
      ["mcp=jira", ["Enrich agent"]],
      ["mcp=jira&mcp=github", ["Triage agent", "Enrich agent"]],
      ["workflow=wf_beta", ["Triage agent"]],
      ["mcp=jira&workflow=wf_beta", []],
    ])("narrows rows for ?%s", (params, expected) => {
      renderCatalog(params)
      for (const name of ["Triage agent", "Enrich agent"]) {
        if (expected.includes(name)) {
          expect(screen.getByText(name)).toBeInTheDocument()
        } else {
          expect(screen.queryByText(name)).not.toBeInTheDocument()
        }
      }
    })

    it("searches nested folders when a filter is active in the folder view", () => {
      mockHasEntitlement.mockReturnValue(true)
      mockUseAgentDirectoryItems.mockReturnValue({
        directoryItems: [
          {
            type: "folder",
            id: "folder-1",
            name: "Nested",
            path: "/nested/",
            created_at: PRESET.created_at,
            updated_at: PRESET.updated_at,
          },
        ],
        directoryItemsIsLoading: false,
        directoryItemsError: null,
      })
      renderCatalog("view=folders&mcp=jira")
      expect(lastOptions(mockUseAgentPresets)?.enabled).toBe(true)
      expect(lastOptions(mockUseAgentDirectoryItems)?.enabled).toBe(false)
      expect(screen.getByText("Enrich agent")).toBeInTheDocument()
      expect(screen.queryByText("Nested")).not.toBeInTheDocument()
    })

    it("keeps the folder listing without an active filter", () => {
      mockHasEntitlement.mockReturnValue(true)
      renderCatalog("view=folders")
      expect(lastOptions(mockUseAgentDirectoryItems)?.enabled).toBe(true)
    })

    it("offers current-folder MCP servers while the workspace list loads", async () => {
      mockHasEntitlement.mockReturnValue(true)
      mockUseScopeCheck.mockImplementation(
        (scope) => scope !== "integration:read"
      )
      mockUseAgentDirectoryItems.mockReturnValue({
        directoryItems: [{ ...ENRICH, type: "preset" }],
        directoryItemsIsLoading: false,
        directoryItemsError: null,
      })
      mockSearchParams.current = new URLSearchParams("view=folders")
      mockUseAgentPresets.mockReturnValue({
        presets: undefined,
        presetsIsLoading: true,
        presetsError: null,
      })
      mockUseWorkflowReferences.mockReturnValue({ workflowReferences: [] })
      renderDashboard()
      await userEvent.click(screen.getByRole("button", { name: "Add filter" }))
      await userEvent.click(await screen.findByText("MCP servers"))
      expect(
        await screen.findByRole("option", { name: /jira/ })
      ).toBeInTheDocument()
    })

    it("offers MCP servers used only in nested folders without integration access", async () => {
      mockHasEntitlement.mockReturnValue(true)
      mockUseScopeCheck.mockImplementation(
        (scope) => scope !== "integration:read"
      )
      mockUseAgentDirectoryItems.mockReturnValue({
        directoryItems: [
          {
            type: "folder",
            id: "folder-1",
            name: "Nested",
            path: "/nested/",
            created_at: PRESET.created_at,
            updated_at: PRESET.updated_at,
          },
        ],
        directoryItemsIsLoading: false,
        directoryItemsError: null,
      })
      renderCatalog("view=folders")
      expect(lastOptions(mockUseAgentPresets)?.enabled).toBe(true)
      await userEvent.click(screen.getByRole("button", { name: "Add filter" }))
      await userEvent.click(await screen.findByText("MCP servers"))
      expect(
        await screen.findByRole("option", { name: /jira/ })
      ).toBeInTheDocument()
    })

    it.each([
      [REFERENCES_LOADING, "Loading workflows..."],
      [
        {
          workflowReferences: undefined,
          workflowReferencesIsLoading: false,
          workflowReferencesError: new Error("boom"),
        },
        "Failed to load workflows.",
      ],
    ])(
      "reflects the references request in the empty workflow filter",
      async (references, message) => {
        renderCatalog("", references)
        await userEvent.click(
          screen.getByRole("button", { name: "Add filter" })
        )
        await userEvent.click(await screen.findByText("Workflows"))
        expect(await screen.findByText(message)).toBeInTheDocument()
      }
    )

    it.each([
      [{ mcpIntegrationsIsLoading: true }, "Loading MCP servers..."],
      [
        { mcpIntegrationsError: new Error("boom") },
        "Failed to load MCP servers.",
      ],
    ])(
      "reflects the MCP integrations request in the empty MCP filter",
      async (state, message) => {
        mockUseListMcpIntegrations.mockReturnValue({
          mcpIntegrations: undefined,
          ...state,
        })
        mockSearchParams.current = new URLSearchParams()
        mockUseAgentPresets.mockReturnValue({
          presets: [],
          presetsIsLoading: false,
          presetsError: null,
        })
        renderDashboard()
        await userEvent.click(
          screen.getByRole("button", { name: "Add filter" })
        )
        await userEvent.click(await screen.findByText("MCP servers"))
        expect(await screen.findByText(message)).toBeInTheDocument()
      }
    )

    it("writes selected MCP servers to the URL", async () => {
      renderCatalog("view=list&mcp=github")
      await userEvent.click(
        screen.getByRole("button", { name: "MCP servers values" })
      )
      await userEvent.click(await screen.findByRole("option", { name: /jira/ }))
      expect(mockReplace).toHaveBeenLastCalledWith(
        "/workspaces/workspace-1/agents?view=list&mcp=github&mcp=jira"
      )
    })

    it("waits for workflow references before applying a workflow filter", () => {
      renderCatalog("workflow=wf_beta", REFERENCES_LOADING)
      expect(screen.queryByText("No agents found")).not.toBeInTheDocument()
      expect(screen.queryByText("Triage agent")).not.toBeInTheDocument()
    })

    it("shows an error when workflow references fail under a workflow filter", () => {
      renderCatalog("workflow=wf_beta", {
        workflowReferences: undefined,
        workflowReferencesIsLoading: false,
        workflowReferencesError: new Error("boom"),
      })
      expect(screen.getByText("Failed to load agents.")).toBeInTheDocument()
    })

    it("does not wait on workflow references without a workflow filter", () => {
      renderCatalog("mcp=jira", REFERENCES_LOADING)
      expect(screen.getByText("Enrich agent")).toBeInTheDocument()
    })

    it.each(["workflow:read", "agent:read"])(
      "hides workflow data without %s",
      (missing) => {
        mockUseScopeCheck.mockImplementation((scope) => scope !== missing)
        renderCatalog("workflow=wf_beta")
        expect(lastOptions(mockUseWorkflowReferences)?.enabled).toBe(false)
        expect(
          screen.queryByRole("button", { name: /Workflows/ })
        ).not.toBeInTheDocument()
        expect(screen.queryByTestId("workflow-badges")).not.toBeInTheDocument()
        expect(screen.getByText("Enrich agent")).toBeInTheDocument()
      }
    )
  })
  describe("Slack placements", () => {
    const AGENTS = [
      { ...PRESET, id: "triage", name: "Triage agent" },
      { ...PRESET, id: "enrich", name: "Enrich agent" },
      { ...PRESET, id: "phish", name: "Phishing agent" },
      { ...PRESET, id: "plain", name: "Plain agent" },
    ]
    const route = (
      channel: string,
      agent: string,
      name: string | null,
      overrides: Partial<AgentChannelWorkspaceRouteRead> = {}
    ) =>
      workspaceRoute({
        provider_channel_id: channel,
        agent_preset_id: agent,
        channel_name: name,
        is_member: name !== null,
        ...overrides,
      })
    // The install's default is triage and it is in every routed channel but
    // C9, and in C3 and C4 without a route; phish also has its own Slack app.
    const ROWS = [
      route("C1", "enrich", "soc-alerts"),
      route("C2", "enrich", "secops", { is_private: true }),
      route("C3", "triage", "general", { routed: false }),
      route("C4", "triage", "random", { routed: false }),
      route("C5", "enrich", "triage-x"),
      route("C9", "phish", null),
      route("C7", "phish", "phish-reports", {
        bot_id: "own-1",
        app_owner: "workspace",
        routed: false,
      }),
    ]

    function serveSlack({
      preview = true,
      install = platformSlackBot({ agent_preset_id: "triage" }),
      rows = ROWS,
      failures = [] as ChannelBotListingFailure[],
      error = null as Error | null,
    } = {}) {
      mockHasEntitlement.mockImplementation(
        (key) => preview && key === "agent_channels_preview"
      )
      serveBots([
        install,
        slackBot({ id: "own-1", agent_preset_id: "phish" }),
        slackBot({ id: "own-2", agent_preset_id: "plain", status: "paused" }),
      ])
      api.listPlatformApps.mockResolvedValue([{ provider: "slack" }])
      // Two pages; the rest arrive only on the second.
      api.listWorkspaceRoutes.mockImplementation(
        ({ cursor }) =>
          new CancelablePromise((resolve, reject) =>
            error
              ? reject(error)
              : resolve({
                  ...(cursor === "page-2"
                    ? routePage(rows.slice(3))
                    : routePage(rows.slice(0, 3), "page-2")),
                  listing_failures: failures,
                })
          )
      )
    }

    function renderCatalog(params = "") {
      mockSearchParams.current = new URLSearchParams(params)
      mockUseAgentPresets.mockReturnValue({
        presets: AGENTS,
        presetsIsLoading: false,
        presetsError: null,
      })
      return renderDashboard()
    }

    function row(name: string) {
      const button = screen.getByText(name).closest("button")
      if (!button) throw new Error(`No row for ${name}`)
      return within(button)
    }

    it("shows the channels each agent answers in from the workspace routes", async () => {
      serveSlack()
      renderCatalog()
      expect(
        await row("Phishing agent").findByText("#phish-reports")
      ).toBeInTheDocument()

      // The install's channels without a route.
      const triage = row("Triage agent")
      expect(triage.getByText("#general")).toBeInTheDocument()
      expect(triage.getByText("#random")).toBeInTheDocument()
      expect(triage.queryByText("All other channels")).not.toBeInTheDocument()
      expect(triage.getAllByLabelText("Slack")).toHaveLength(2)

      const enrich = row("Enrich agent")
      expect(enrich.getByText("secops")).toBeInTheDocument()
      expect(enrich.getByLabelText("Private channel")).toBeInTheDocument()
      expect(enrich.getByText("#soc-alerts")).toBeInTheDocument()
      expect(enrich.queryByText("#triage-x")).not.toBeInTheDocument()
      // Every badge carries the Slack icon; the overflow does not.
      expect(enrich.getAllByLabelText("Slack")).toHaveLength(2)
      await userEvent.hover(enrich.getByText("+1"))
      expect(await screen.findByRole("tooltip")).toHaveTextContent("#triage-x")

      // Its own app's channels; a routed channel the install is not in has no
      // name, so it shows no badge.
      const phish = row("Phishing agent")
      expect(phish.getByText("#phish-reports")).toBeInTheDocument()
      expect(phish.queryByText("All channels")).not.toBeInTheDocument()
      expect(phish.queryByText("C9")).not.toBeInTheDocument()
      // Every page is read at the API's cap, unsearched.
      expect(api.listWorkspaceRoutes.mock.calls.map(([call]) => call)).toEqual([
        { workspaceId: "workspace-1", limit: 200, cursor: null },
        { workspaceId: "workspace-1", limit: 200, cursor: "page-2" },
      ])
      expect(api.listChannels).not.toHaveBeenCalled()
      expect(api.listRoutes).not.toHaveBeenCalled()
      expect(api.listRoutableChannels).not.toHaveBeenCalled()

      // A paused bot of its own does not answer.
      expect(
        row("Plain agent").queryByTestId("slack-badges")
      ).not.toBeInTheDocument()
    })

    it("names a channel once when two bots reach one agent there, sorted by name", async () => {
      serveSlack({
        rows: [
          route("C2", "phish", "zeta", { routed: false }),
          route("C3", "phish", "mid", { routed: false }),
          route("C3", "phish", "mid", {
            bot_id: "own-1",
            app_owner: "workspace",
            routed: false,
          }),
          route("C1", "phish", "alpha", {
            bot_id: "own-1",
            app_owner: "workspace",
            routed: false,
          }),
        ],
        install: platformSlackBot({ agent_preset_id: "phish" }),
      })
      renderCatalog()
      const phish = row("Phishing agent")
      expect(await phish.findByText("#alpha")).toBeInTheDocument()
      expect(phish.getByText("#mid")).toBeInTheDocument()
      expect(phish.getAllByLabelText("Slack")).toHaveLength(2)
      expect(phish.getByText("+1")).toBeInTheDocument()
    })

    it("falls back to answering everywhere when a bot's channels cannot be listed", async () => {
      serveSlack({
        rows: ROWS.filter((r) => r.routed).map((r) => ({
          ...r,
          channel_name: null,
          is_member: null,
          name_unavailable: true,
        })),
        failures: [
          { bot_id: "platform-1", needs_reinstall: false },
          { bot_id: "own-1", needs_reinstall: false },
        ],
      })
      renderCatalog("view=list")
      expect(
        await row("Triage agent").findByText("All other channels")
      ).toBeInTheDocument()
      expect(
        row("Phishing agent").getByText("All channels")
      ).toBeInTheDocument()
      expect(
        row("Enrich agent").queryByTestId("slack-badges")
      ).not.toBeInTheDocument()
    })

    it("falls back to answering everywhere when the routes cannot be read", async () => {
      serveSlack({ error: apiError(400, { detail: "no" }) })
      renderCatalog("view=list")
      expect(
        await row("Triage agent").findByText("All other channels")
      ).toBeInTheDocument()
      expect(
        row("Phishing agent").getByText("All channels")
      ).toBeInTheDocument()
    })

    it("asks for a reinstall when a custom app cannot list its channels", async () => {
      serveSlack({
        rows: ROWS.filter((r) => r.bot_id === "platform-1"),
        failures: [{ bot_id: "own-1", needs_reinstall: true }],
      })
      renderCatalog()
      const badge = await row("Phishing agent").findByText("All channels")
      await userEvent.hover(badge)
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Reinstall to show channels"
      )
    })

    it.each([
      ["the preview", { preview: false }, ""],
      ["agent:read", {}, "agent:read"],
    ])("fetches and shows nothing without %s", (_, slack, missingScope) => {
      serveSlack(slack)
      mockUseScopeCheck.mockImplementation((scope) => scope !== missingScope)
      renderCatalog()
      expect(screen.getByText("Triage agent")).toBeInTheDocument()
      expect(screen.getByText("Plain agent")).toBeInTheDocument()
      expect(screen.queryByTestId("slack-badges")).not.toBeInTheDocument()
      expect(api.listBots).not.toHaveBeenCalled()
      expect(api.listPlatformApps).not.toHaveBeenCalled()
      expect(api.listWorkspaceRoutes).not.toHaveBeenCalled()
    })

    it("shows only a custom app's channels for a disconnected install", async () => {
      serveSlack({
        install: platformSlackBot({
          agent_preset_id: "triage",
          status: "disconnected",
        }),
      })
      renderCatalog()
      expect(
        await row("Phishing agent").findByText("#phish-reports")
      ).toBeInTheDocument()
      expect(
        row("Triage agent").queryByTestId("slack-badges")
      ).not.toBeInTheDocument()
      expect(
        row("Enrich agent").queryByTestId("slack-badges")
      ).not.toBeInTheDocument()
    })
  })
})
