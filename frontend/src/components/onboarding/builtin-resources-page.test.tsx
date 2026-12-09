import { fireEvent, render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ContentPackRead, DetachedCopyRead, WebhookRead } from "@/client"
import { BuiltinResourcesPage } from "@/components/onboarding/builtin-resources-page"

const mockInstallContentPack = jest.fn()
const mockInstallState: { error: Error | null } = { error: null }
const mockSetWorkflowScheduleStatus = jest.fn()
const mockUseContentPack = jest.fn()
const mockUseManagedResources = jest.fn()
const mockUseAppInfo = jest.fn()
const mockUseScopeCheck = jest.fn()
const mockUseWebhook = jest.fn()
const mockIsManaged = jest.fn()
let mockBuiltinFlagOn = true

const mockWebhook: WebhookRead = {
  id: "webhook-1",
  secret: "",
  status: "offline",
  workflow_id: "wf-1",
  url: "https://example.test/webhook",
}

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) =>
      mockBuiltinFlagOn && flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: jest.fn(), push: jest.fn() }),
  usePathname: () => "/workspaces/ws-1/library",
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
  useWebhook: (...args: unknown[]) => mockUseWebhook(...args),
}))

jest.mock("@/components/builder/panel/trigger-panel", () => ({
  WebhookControls: (props: { readOnly: boolean }) => (
    <div data-testid="webhook-controls" data-read-only={props.readOnly}>
      Webhook settings controls
    </div>
  ),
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
    mockBuiltinFlagOn = true
    mockInstallState.error = null
    mockUseAppInfo.mockReturnValue({
      appInfo: { ee_multi_tenant: false },
      appInfoIsLoading: false,
    })
    mockUseScopeCheck.mockReturnValue(true)
    mockIsManaged.mockReturnValue(false)
    mockUseWebhook.mockReturnValue({
      data: mockWebhook,
      isLoading: false,
      isError: false,
    })
    mockUseManagedResources.mockReturnValue({
      managedResources: [],
      detachedCopies: [],
      isLoading: false,
      isManaged: mockIsManaged,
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

  it.each([
    { label: "multi-tenant", multiTenant: true, flagEnabled: true },
    { label: "feature flag off", multiTenant: false, flagEnabled: false },
  ])(
    "hides pack actions on $label deployments",
    ({ multiTenant, flagEnabled }) => {
      mockBuiltinFlagOn = flagEnabled
      mockUseAppInfo.mockReturnValue({
        appInfo: { ee_multi_tenant: multiTenant },
        appInfoIsLoading: false,
      })
      const base = baseBundle({
        installed: false,
        installed_version: null,
        agent_ids: {},
        skill_ids: {},
        table_ids: {},
      })
      const bundle: ContentPackRead = {
        ...base,
        workflows: [
          {
            alias: "tc_placeholder",
            title: "Placeholder workflow",
            description: "A placeholder.",
            installed: true,
            active: true,
            ready: true,
            requires: ["crowdstrike"],
            missing_connections: [],
            writes_tables: [],
            schedules: [
              { id: "schedule-1", status: "offline", every_seconds: 3600 },
            ],
            online: false,
          },
        ],
        install: {
          ...base.install,
          installed: false,
          installed_version: null,
          workflow_ids: { tc_placeholder: "workflow-1" },
        },
      }
      mockUseContentPack.mockReturnValue({
        contentPack: bundle,
        contentPackLoading: false,
        contentPackError: null,
      })

      render(<BuiltinResourcesPage workspaceId="ws-1" />)

      expect(
        screen.queryByRole("button", { name: "Install built-in resources" })
      ).not.toBeInTheDocument()
      expect(
        screen.queryByRole("button", { name: "Connect tools" })
      ).not.toBeInTheDocument()
      expect(
        screen.queryByRole("button", { name: "Connect CrowdStrike Falcon" })
      ).not.toBeInTheDocument()
      expect(
        screen.queryByRole("button", { name: /Detached copies/i })
      ).not.toBeInTheDocument()
      expect(
        screen.queryByRole("button", {
          name: "Enable schedule for Placeholder workflow",
        })
      ).not.toBeInTheDocument()
      expect(
        screen.queryByRole("button", {
          name: "Webhook for Placeholder workflow",
        })
      ).not.toBeInTheDocument()
    }
  )

  it.each([
    "agent:create",
    "agent:update",
    "table:create",
    "table:update",
    "workflow:create",
    "workflow:update",
    "schedule:create",
    "schedule:update",
  ])("requires %s before showing the install CTA", (missingScope) => {
    mockUseScopeCheck.mockImplementation(
      (scope: string) => scope !== missingScope
    )
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle({
        installed: false,
        installed_version: null,
      }),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(
      screen.queryByRole("button", { name: "Install built-in resources" })
    ).not.toBeInTheDocument()
  })

  it.each([
    {
      missingScope: "workspace:update",
      agentDetachEnabled: false,
      workflowDetachEnabled: false,
    },
    {
      missingScope: "agent:create",
      agentDetachEnabled: false,
      workflowDetachEnabled: true,
    },
    {
      missingScope: "agent:update",
      agentDetachEnabled: false,
      workflowDetachEnabled: true,
    },
    {
      missingScope: "workflow:create",
      agentDetachEnabled: true,
      workflowDetachEnabled: false,
    },
    {
      missingScope: "workflow:update",
      agentDetachEnabled: true,
      workflowDetachEnabled: false,
    },
  ])(
    "requires workspace and resource writer scopes for detach without $missingScope",
    async ({ missingScope, agentDetachEnabled, workflowDetachEnabled }) => {
      const user = userEvent.setup()
      mockUseScopeCheck.mockImplementation(
        (scope: string) => scope !== missingScope
      )
      const base = baseBundle()
      const bundle: ContentPackRead = {
        ...base,
        workflows: [
          {
            alias: "tc_placeholder",
            title: "Placeholder workflow",
            description: "A placeholder.",
            installed: true,
            active: true,
            ready: true,
            requires: ["crowdstrike"],
            missing_connections: [],
            writes_tables: [],
            schedules: [],
            online: false,
          },
        ],
        install: {
          ...base.install,
          workflow_ids: { tc_placeholder: "workflow-1" },
        },
      }
      mockUseContentPack.mockReturnValue({
        contentPack: bundle,
        contentPackLoading: false,
        contentPackError: null,
      })

      render(<BuiltinResourcesPage workspaceId="ws-1" />)

      const agentRow = screen
        .getByText("Endpoint triage agent")
        .closest('[role="row"]')
      expect(agentRow).not.toBeNull()
      await user.click(
        within(agentRow as HTMLElement).getByRole("button", { name: "More" })
      )
      const agentDetachItem = screen
        .getByText("Detach a copy")
        .closest('[role="menuitem"]')
      if (agentDetachEnabled) {
        expect(agentDetachItem).not.toHaveAttribute("aria-disabled", "true")
      } else {
        expect(agentDetachItem).toHaveAttribute("aria-disabled", "true")
      }

      await user.keyboard("{Escape}")
      const workflowRow = screen
        .getByText("Placeholder workflow")
        .closest('[role="row"]')
      expect(workflowRow).not.toBeNull()
      await user.click(
        within(workflowRow as HTMLElement).getByRole("button", { name: "More" })
      )
      if (workflowDetachEnabled) {
        expect(
          screen.getByText("Detach a copy").closest('[role="menuitem"]')
        ).not.toHaveAttribute("aria-disabled", "true")
      } else {
        expect(
          screen.getByText("Detach a copy").closest('[role="menuitem"]')
        ).toHaveAttribute("aria-disabled", "true")
      }
    }
  )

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

  it("shows readiness reasons in the status tooltip and accessible label", async () => {
    const user = userEvent.setup()
    const bundle = baseBundle()
    bundle.agents[0].needs_model = true
    mockUseContentPack.mockReturnValue({
      contentPack: bundle,
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    const status = screen.getByRole("img", {
      name: "Not ready · Needs a model",
    })
    expect(status).toBeInTheDocument()
    expect(screen.queryByText("Needs a model")).not.toBeInTheDocument()
    await user.hover(status)
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Not ready · Needs a model"
    )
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

    const enableButton = screen.getByRole("button", {
      name: "Enable schedule for CrowdStrike device inventory",
    })
    await user.hover(enableButton)
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Every hour · Paused · Click to enable"
    )
    mockSetWorkflowScheduleStatus.mockRejectedValueOnce(
      new Error("Schedule update failed")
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
      "Every hour · Active · Click to pause"
    )
    await user.click(pauseButton)
    expect(mockSetWorkflowScheduleStatus).toHaveBeenCalledWith({
      scheduleId: "sch-live",
      status: "offline",
    })
  })

  it("hides schedule mutations without schedule:update", () => {
    mockUseScopeCheck.mockImplementation(
      (scope: string) => scope !== "schedule:update"
    )
    const bundle: ContentPackRead = {
      ...baseBundle(),
      workflows: [
        {
          alias: "tc_placeholder",
          title: "Placeholder workflow",
          description: "A placeholder.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          missing_connections: [],
          writes_tables: [],
          schedules: [
            { id: "schedule-1", status: "offline", every_seconds: 3600 },
          ],
          online: false,
        },
      ],
      install: {
        ...baseBundle().install,
        workflow_ids: { tc_placeholder: "workflow-1" },
      },
    }
    mockUseContentPack.mockReturnValue({
      contentPack: bundle,
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    expect(
      screen.queryByRole("button", {
        name: "Enable schedule for Placeholder workflow",
      })
    ).not.toBeInTheDocument()
  })

  it("renders the Library columns in the requested order", () => {
    mockUseContentPack.mockReturnValue({
      contentPack: baseBundle(),
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)

    const headers = within(screen.getByRole("table"))
      .getAllByRole("columnheader")
      .map((header) => header.textContent?.trim())
    expect(headers).toEqual([
      "Type",
      "Name",
      "Slug",
      "Description",
      "Integrations",
      "Status",
      "Triggers",
      "Actions",
    ])
  })

  it("renders a non-clickable schedule icon when the workflow is not ready", () => {
    const bundle: ContentPackRead = {
      ...baseBundle(),
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          description: "Syncs CrowdStrike hosts.",
          installed: true,
          active: false,
          ready: false,
          requires: ["crowdstrike"],
          missing_connections: ["crowdstrike"],
          writes_tables: ["tc_devices"],
          schedules: [{ id: "sch-1", status: "offline", every_seconds: 3600 }],
          online: false,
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

    expect(
      screen.getByRole("img", { name: "Every hour · Paused" })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", {
        name: "Enable schedule for CrowdStrike device inventory",
      })
    ).not.toBeInTheDocument()
  })

  it("opens webhook settings from the workflow trigger icon", async () => {
    const user = userEvent.setup()
    mockIsManaged.mockReturnValue(true)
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
          schedules: [],
          online: false,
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

    await user.click(
      screen.getByRole("button", {
        name: "Webhook for CrowdStrike device inventory",
      })
    )

    const dialog = screen.getByRole("dialog")
    expect(
      within(dialog).getByRole("heading", { name: "Webhook" })
    ).toBeInTheDocument()
    expect(
      within(dialog).getByText("CrowdStrike device inventory")
    ).toBeInTheDocument()
    expect(
      within(dialog).getByText("Webhook settings controls")
    ).toBeInTheDocument()
    expect(within(dialog).getByTestId("webhook-controls")).toHaveAttribute(
      "data-read-only",
      "true"
    )
  })

  it("makes webhook controls read-only without workflow:update", async () => {
    const user = userEvent.setup()
    mockUseScopeCheck.mockImplementation(
      (scope: string) => scope !== "workflow:update"
    )
    const bundle: ContentPackRead = {
      ...baseBundle(),
      workflows: [
        {
          alias: "tc_placeholder",
          title: "Placeholder workflow",
          description: "A placeholder.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          missing_connections: [],
          writes_tables: [],
          schedules: [],
          online: false,
        },
      ],
      install: {
        ...baseBundle().install,
        workflow_ids: { tc_placeholder: "workflow-1" },
      },
    }
    mockUseContentPack.mockReturnValue({
      contentPack: bundle,
      contentPackLoading: false,
      contentPackError: null,
    })

    render(<BuiltinResourcesPage workspaceId="ws-1" />)
    await user.click(
      screen.getByRole("button", {
        name: "Webhook for Placeholder workflow",
      })
    )

    expect(screen.getByTestId("webhook-controls")).toHaveAttribute(
      "data-read-only",
      "true"
    )
  })

  it("hides the webhook icon without workflow read permission", () => {
    mockUseScopeCheck.mockImplementation((scope: string) => {
      return scope !== "workflow:read"
    })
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
          schedules: [],
          online: false,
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

    expect(
      screen.queryByRole("button", {
        name: "Webhook for CrowdStrike device inventory",
      })
    ).not.toBeInTheDocument()
    expect(mockUseWebhook).toHaveBeenCalledWith("ws-1", "wf-1", {
      enabled: false,
    })
  })
})
