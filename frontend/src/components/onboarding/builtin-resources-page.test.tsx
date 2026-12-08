import { fireEvent, render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ContentPackRead, DetachedCopyRead } from "@/client"
import { BuiltinResourcesPage } from "@/components/onboarding/builtin-resources-page"

const mockInstallContentPack = jest.fn()
const mockInstallState: { error: Error | null } = { error: null }
const mockSetWorkflowScheduleStatus = jest.fn()
const mockUseContentPack = jest.fn()
const mockUseManagedResources = jest.fn()
const mockUseAppInfo = jest.fn()
const mockUseScopeCheck = jest.fn()

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) => flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: jest.fn(), push: jest.fn() }),
  usePathname: () => "/workspaces/ws-1/resources",
  useSearchParams: () => new URLSearchParams(),
}))

jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: (...args: unknown[]) => mockUseContentPack(...args),
  useInstallContentPack: () => ({
    installContentPack: mockInstallContentPack,
    installPending: false,
    installError: mockInstallState.error,
  }),
  useSetWorkflowScheduleStatus: () => ({
    setWorkflowScheduleStatus: mockSetWorkflowScheduleStatus,
    schedulePending: false,
    scheduleError: null,
  }),
  SETUP_PARAM: "setup",
  CONNECT_PARAM: "connect",
  isSetupStep: () => false,
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: (...args: unknown[]) => mockUseManagedResources(...args),
  useDetachManagedResource: () => ({
    detachResource: jest.fn(),
    detachPending: false,
    detachError: null,
    resetDetach: jest.fn(),
  }),
}))

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => mockUseAppInfo(),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (...args: unknown[]) => mockUseScopeCheck(...args),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

function baseBundle(
  overrides: Partial<ContentPackRead["install"]> = {}
): ContentPackRead {
  return {
    version: "0.1.0",
    categories: [{ id: "edr", name: "EDR" }],
    connections: [
      {
        id: "crowdstrike",
        name: "CrowdStrike Falcon",
        category: "edr",
        namespace: "tools.crowdstrike",
        status: "not_connected",
        auth: [],
      },
    ],
    skills: [
      {
        slug: "tc-edr-crowdstrike",
        title: "CrowdStrike hosts",
        description: "Query CrowdStrike devices and detections.",
        category: "edr",
        connection: "crowdstrike",
        tools: ["tools.crowdstrike.list_devices"],
        active: false,
      },
    ],
    agents: [
      {
        slug: "tc-endpoint-triage-agent",
        name: "Endpoint triage agent",
        description: "Investigate endpoint alerts.",
        installed: overrides.installed ?? true,
        ready: false,
        slots: [
          {
            category: "edr",
            category_name: "EDR",
            required: true,
            active_skills: [],
            connections: ["CrowdStrike Falcon"],
          },
        ],
        missing_slots: ["edr"],
        needs_model: false,
      },
    ],
    workflows: [],
    tables: [],
    model: { ready: true },
    install: {
      installed: true,
      installed_version: "0.1.0",
      available_version: "0.1.0",
      has_managed_target: false,
      agent_ids: { "tc-endpoint-triage-agent": "agent-1" },
      skill_ids: { "tc-edr-crowdstrike": "skill-1" },
      table_ids: { tc_devices: "table-1" },
      ...overrides,
    },
  }
}

describe("BuiltinResourcesPage", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockInstallState.error = null
    mockUseAppInfo.mockReturnValue({
      appInfo: { ee_multi_tenant: false },
      appInfoIsLoading: false,
    })
    mockUseScopeCheck.mockReturnValue(true)
    mockUseManagedResources.mockReturnValue({
      managedResources: [],
      detachedCopies: [],
      isLoading: false,
      isManaged: () => false,
      getManaged: () => undefined,
      getDetachedCopy: () => undefined,
    })
  })

  it("shows Install built-in resources CTA for existing uninstalled workspaces", () => {
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle({
        installed: false,
        installed_version: null,
        agent_ids: {},
        skill_ids: {},
        table_ids: {},
      }),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    const button = screen.getByRole("button", {
      name: "Install built-in resources",
    })
    fireEvent.click(button)
    expect(mockInstallContentPack).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/come later/i)).not.toBeInTheDocument()
  })

  it("shows an install name conflict inline next to the Install button", () => {
    mockInstallState.error = Object.assign(new Error("Conflict"), {
      body: {
        detail: {
          code: "content_pack_name_collision",
          message:
            "Cannot install built-in content pack because existing workspace resources use reserved names: tc_devices.",
        },
      },
    })
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle({ installed: false, installed_version: null }),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(screen.getByText(/reserved names: tc_devices/)).toBeInTheDocument()
    fireEvent.click(
      screen.getByRole("button", { name: "Install built-in resources" })
    )
    expect(mockInstallContentPack).toHaveBeenCalledTimes(1)
  })

  it("shows skill titles and names the missing category on agent Connect buttons", async () => {
    const user = userEvent.setup()
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle(),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(screen.getByText("CrowdStrike hosts")).toBeInTheDocument()
    expect(
      screen.getAllByRole("button", { name: "Connect CrowdStrike Falcon" })
    ).toHaveLength(2)
    const agentRow = screen
      .getByText("Endpoint triage agent")
      .closest('[role="row"]')
    expect(agentRow).not.toBeNull()
    await user.hover(
      within(agentRow as HTMLElement).getByRole("button", {
        name: "Connect CrowdStrike Falcon",
      })
    )
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Connect EDR")
    expect(screen.queryByText(/^Connect an EDR$/)).not.toBeInTheDocument()
  })

  it("hides install CTA on managed rollout workspaces", () => {
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle({
        installed: false,
        has_managed_target: true,
      }),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(
      screen.queryByRole("button", { name: "Install built-in resources" })
    ).not.toBeInTheDocument()
  })

  it("opens Detached copies dialog listing workspace detached copies", () => {
    const detached: DetachedCopyRead[] = [
      {
        resource_type: "skill",
        local_id: "skill-copy-1",
        original_local_id: "skill-1",
        original_name: "tc-edr-crowdstrike",
        detached_at: "2026-12-06T12:00:00Z",
      },
    ]
    mockUseManagedResources.mockReturnValue({
      managedResources: [],
      detachedCopies: detached,
      isLoading: false,
      isManaged: () => false,
      getManaged: () => undefined,
      getDetachedCopy: () => undefined,
    })
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle(),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    const button = screen.getByRole("button", { name: /Detached copies/i })
    expect(button).toBeEnabled()
    expect(button).toHaveTextContent("1")
    fireEvent.click(button)

    const dialog = screen.getByRole("dialog")
    expect(within(dialog).getByText("tc-edr-crowdstrike")).toBeInTheDocument()
    expect(within(dialog).getByRole("link", { name: /Open/i })).toHaveAttribute(
      "href",
      "/workspaces/ws-1/skills/skill-copy-1"
    )
  })

  it("shows empty state in Detached copies dialog when none exist", () => {
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle(),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    fireEvent.click(screen.getByRole("button", { name: /Detached copies/i }))
    const dialog = screen.getByRole("dialog")
    expect(
      within(dialog).getByText(/No detached copies yet/i)
    ).toBeInTheDocument()
  })

  it("renders built-in workflows section with ready/not-ready states and schedule toggle", async () => {
    const user = userEvent.setup()
    const bundle: ContentPackRead = {
      ...baseBundle(),
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          description: "Syncs CrowdStrike hosts.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          missing_connections: [],
          writes_tables: ["tc_devices"],
          schedules: [{ id: "sch-1", status: "offline", every_seconds: 3600 }],
          online: false,
        },
        {
          alias: "tc_inventory_sentinelone",
          title: "SentinelOne device inventory",
          description: "Syncs SentinelOne endpoints.",
          installed: true,
          active: false,
          ready: false,
          requires: ["crowdstrike"],
          missing_connections: ["crowdstrike"],
          writes_tables: ["tc_devices"],
          schedules: [],
          online: false,
        },
      ],
      install: {
        ...baseBundle().install,
        workflow_ids: {
          tc_inventory_crowdstrike: "wf-1",
          tc_inventory_sentinelone: "wf-2",
        },
      },
    }
    mockUseContentPack.mockReturnValue({
      contentPack: bundle,
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(screen.getByText("CrowdStrike device inventory")).toBeInTheDocument()
    expect(screen.getByText("SentinelOne device inventory")).toBeInTheDocument()
    expect(
      screen.getByRole("img", { name: "Schedule offline" })
    ).toBeInTheDocument()

    const enableButton = screen.getByRole("button", {
      name: "Enable schedule for CrowdStrike device inventory",
    })
    await user.hover(enableButton)
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Enable schedule"
    )
    await user.click(enableButton)
    expect(mockSetWorkflowScheduleStatus).toHaveBeenCalledWith({
      scheduleId: "sch-1",
      status: "online",
    })
  })

  it("pauses the online schedule when an older one is offline", async () => {
    const user = userEvent.setup()
    const bundle: ContentPackRead = {
      ...baseBundle(),
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          description: "Syncs CrowdStrike hosts.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          missing_connections: [],
          writes_tables: ["tc_devices"],
          schedules: [
            { id: "sch-old", status: "offline", every_seconds: 3600 },
            { id: "sch-live", status: "online", every_seconds: 3600 },
          ],
          online: true,
        },
      ],
      install: {
        ...baseBundle().install,
        workflow_ids: { tc_inventory_crowdstrike: "wf-1" },
      },
    }
    mockUseContentPack.mockReturnValue({
      contentPack: bundle,
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    const pauseButton = screen.getByRole("button", {
      name: "Pause schedule for CrowdStrike device inventory",
    })
    await user.hover(pauseButton)
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Pause schedule"
    )
    await user.click(pauseButton)
    expect(mockSetWorkflowScheduleStatus).toHaveBeenCalledWith({
      scheduleId: "sch-live",
      status: "offline",
    })
  })
})
