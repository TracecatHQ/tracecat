/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import type { ContentPackRead } from "@/client"
import { SetupTracecatDialog } from "@/components/onboarding/setup-tracecat-dialog"

const mockRouterReplace = jest.fn()
const mockAgentCreateProviderCredentials = jest.fn()
const mockAgentUpdateProviderCredentials = jest.fn()
const mockGetWorkspaceModels = jest.fn()
const mockUpdateDefaultModel = jest.fn()
const mockRefetchBundle = jest.fn()
const mockInstallContentPack = jest.fn()
const mockSetWorkflowScheduleStatus = jest.fn()
const mockDisconnectConnection = jest.fn()
const mockSaveConnection = jest.fn()
const mockTestConnection = jest.fn()
const mockInvalidateQueries = jest.fn()
const mockSetQueryData = jest.fn()

let mockPathname = "/workspaces/ws-1/agents"
let mockSearchParams = new URLSearchParams()
let mockAppInfo: { ee_multi_tenant: boolean } | undefined = {
  ee_multi_tenant: false,
}
let mockBundle: ContentPackRead

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mockRouterReplace }),
  usePathname: () => mockPathname,
  useSearchParams: () => mockSearchParams,
}))

jest.mock("@/client", () => ({
  agentCreateProviderCredentials: (...args: unknown[]) =>
    mockAgentCreateProviderCredentials(...args),
  agentUpdateProviderCredentials: (...args: unknown[]) =>
    mockAgentUpdateProviderCredentials(...args),
  getWorkspaceModels: (...args: unknown[]) => mockGetWorkspaceModels(...args),
}))

jest.mock("@/components/icons", () => ({
  ProviderIcon: () => <span data-testid="provider-icon" />,
  getModelProviderIconId: (provider: string) => provider,
  getIconSource: (key: string) =>
    key === "tools"
      ? "tools-generic"
      : key.startsWith("tools.") && key !== "tools.unknown_vendor"
        ? `icon-${key}`
        : "default",
  getIcon: (key: string, props?: { className?: string }) => (
    <span data-testid={`vendor-logo-${key}`} className={props?.className} />
  ),
}))

jest.mock("@/components/service-account-json-uploader", () => ({
  ServiceAccountJsonUploader: () => null,
}))

jest.mock("@/components/ui/dialog", () => ({
  Dialog: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? <div role="dialog">{children}</div> : null,
  DialogContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogTitle: ({ children }: { children: ReactNode }) => <h1>{children}</h1>,
  DialogBody: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  DialogDescription: ({ children }: { children: ReactNode }) => (
    <p>{children}</p>
  ),
  DialogFooter: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogHeader: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
}))

jest.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    children,
  }: {
    value?: string
    onValueChange?: (value: string) => void
    children: ReactNode
  }) => (
    <div data-testid="select" data-value={value}>
      {children}
      <button
        type="button"
        data-testid="select-trigger-change"
        onClick={() => onValueChange?.(value ?? "")}
      />
    </div>
  ),
  SelectTrigger: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  SelectValue: ({ placeholder }: { placeholder?: string }) => (
    <span>{placeholder}</span>
  ),
  SelectContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
    <div data-value={value}>{children}</div>
  ),
}))

jest.mock("@/hooks/use-content-pack", () => ({
  CONNECT_PARAM: "connect",
  SETUP_PARAM: "setup",
  isSetupStep: (v: string | null) =>
    v === "model" || v === "tools" || v === "done",
  useContentPack: () => ({
    contentPack: mockBundle,
    refetchContentPack: mockRefetchBundle,
  }),
  useInstallContentPack: () => ({
    installContentPack: mockInstallContentPack,
    installPending: false,
    installError: null,
  }),
  useSetWorkflowScheduleStatus: () => ({
    setWorkflowScheduleStatus: mockSetWorkflowScheduleStatus,
    schedulePending: false,
    scheduleError: null,
  }),
  useDisconnectConnection: () => ({
    disconnectConnection: mockDisconnectConnection,
    disconnectPending: false,
    disconnectError: null,
  }),
  useSaveConnection: () => ({
    saveConnection: mockSaveConnection,
    savePending: false,
  }),
  useTestConnection: () => ({
    testConnection: mockTestConnection,
    testPending: false,
    testError: null,
  }),
}))

jest.mock("@/hooks/use-integration-actions", () => ({
  useConnectProvider: () => ({ connect: jest.fn(), isConnecting: false }),
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({
    invalidateQueries: mockInvalidateQueries,
    setQueryData: mockSetQueryData,
  }),
}))

const OPENAI_PROVIDER_CONFIG = {
  provider: "openai",
  label: "OpenAI",
  fields: [
    {
      key: "OPENAI_API_KEY",
      label: "API Key",
      type: "password",
      description: "Your OpenAI API key.",
      required: true,
    },
  ],
}
const MOCK_PROVIDER_CONFIGS = [OPENAI_PROVIDER_CONFIG]
const MOCK_PROVIDERS_STATUS = { openai: false }
const MOCK_EMPTY_MODELS: never[] = []
let mockOrgScopes: string[] = ["agent:update", "agent:read"]

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({ appInfo: mockAppInfo, appInfoIsLoading: false }),
  useUserScopes: () => ({
    userScopes: { scopes: mockOrgScopes },
    isLoading: false,
  }),
  useProviderCredentialConfigs: () => ({
    providerConfigs: MOCK_PROVIDER_CONFIGS,
    providerConfigsLoading: false,
  }),
  useProviderCredentialConfig: (provider: string | null) => ({
    providerConfig: provider === "openai" ? OPENAI_PROVIDER_CONFIG : undefined,
    providerConfigLoading: false,
    providerConfigError: null,
  }),
  useModelProvidersStatus: () => ({ providersStatus: MOCK_PROVIDERS_STATUS }),
  useWorkspaceAgentModels: () => ({
    models: MOCK_EMPTY_MODELS,
    defaultCatalogId: null,
  }),
  useAgentDefaultModel: () => ({
    updateDefaultModel: mockUpdateDefaultModel,
    isUpdating: false,
  }),
}))

function baseBundle(modelReady: boolean): ContentPackRead {
  return {
    version: "1",
    categories: [{ id: "identity", name: "Identity" }],
    connections: [
      {
        id: "okta",
        name: "Okta",
        category: "identity",
        namespace: "okta",
        status: "not_connected",
        auth: [],
      },
    ],
    skills: [],
    agents: [],
    workflows: [],
    tables: [],
    model: modelReady
      ? {
          ready: true,
          model_provider: "openai",
          model_name: "gpt-5.4",
        }
      : { ready: false, reason: "no_default" },
    install: {
      installed: true,
      agent_ids: {},
      skill_ids: {},
      table_ids: {},
    },
  }
}

describe("SetupTracecatDialog", () => {
  beforeEach(() => {
    window.localStorage.clear()
    mockRouterReplace.mockReset()
    mockAgentCreateProviderCredentials.mockReset().mockResolvedValue({})
    mockAgentUpdateProviderCredentials.mockReset().mockResolvedValue({})
    mockGetWorkspaceModels.mockReset().mockResolvedValue({
      items: [
        {
          id: "cat-1",
          custom_provider_id: null,
          organization_id: null,
          model_provider: "openai",
          model_name: "gpt-5.4",
          model_metadata: null,
          lifecycle: null,
        },
      ],
      default_catalog_id: null,
      has_org_default: false,
      workspace_subset_disabled: false,
    })
    mockUpdateDefaultModel.mockReset().mockResolvedValue({})
    mockInvalidateQueries.mockReset().mockResolvedValue(undefined)
    mockSetQueryData.mockReset()
    mockAppInfo = { ee_multi_tenant: false }
    mockOrgScopes = ["agent:update", "agent:read"]
    mockPathname = "/workspaces/ws-1/agents"
    mockSearchParams = new URLSearchParams("setup=model")
    mockBundle = baseBundle(false)
    mockRefetchBundle.mockReset().mockResolvedValue({ data: baseBundle(true) })
    mockInstallContentPack.mockReset().mockResolvedValue(undefined)
    mockSetWorkflowScheduleStatus.mockReset().mockResolvedValue(undefined)
    mockDisconnectConnection.mockReset().mockResolvedValue(undefined)
    mockSaveConnection.mockReset().mockResolvedValue(undefined)
    mockTestConnection.mockReset().mockResolvedValue({
      connection_id: "okta",
      outcome: "ok",
      definitive_auth_failure: false,
      http_status: 200,
      message: "Connected to Okta (HTTP 200).",
      tested_at: "2026-12-06T12:00:00Z",
    })
  })

  it("saves provider credentials inline, sets the default model, and continues without putting credentials in the URL", async () => {
    const { rerender } = render(<SetupTracecatDialog workspaceId="ws-1" />)

    const apiKeyInput = screen.getByPlaceholderText("Enter your api key")
    expect(apiKeyInput).toHaveAttribute("type", "password")

    fireEvent.change(apiKeyInput, {
      target: { value: "sk-test-secret-value-123" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(mockAgentCreateProviderCredentials).toHaveBeenCalledWith({
        requestBody: {
          provider: "openai",
          credentials: { OPENAI_API_KEY: "sk-test-secret-value-123" },
        },
      })
    })
    expect(mockUpdateDefaultModel).toHaveBeenCalledWith("cat-1")
    expect(mockRefetchBundle).toHaveBeenCalled()

    // Re-render with updated ready bundle and advance via Continue.
    mockBundle = baseBundle(true)
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("openai / gpt-5.4")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Continue" }))

    expect(mockRouterReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/agents?setup=tools",
      { scroll: false }
    )
    for (const call of mockRouterReplace.mock.calls) {
      expect(String(call[0])).not.toContain("sk-test-secret-value-123")
    }
  })

  it("does not overwrite an existing org default model that is excluded from this workspace", async () => {
    mockGetWorkspaceModels.mockResolvedValue({
      items: [
        {
          id: "cat-1",
          custom_provider_id: null,
          organization_id: null,
          model_provider: "openai",
          model_name: "gpt-5.4",
          model_metadata: null,
          lifecycle: null,
        },
      ],
      default_catalog_id: null,
      has_org_default: true,
      workspace_subset_disabled: false,
    })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.change(screen.getByPlaceholderText("Enter your api key"), {
      target: { value: "sk-test-secret-value-456" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(mockAgentCreateProviderCredentials).toHaveBeenCalled()
      expect(mockRefetchBundle).toHaveBeenCalled()
    })
    expect(mockUpdateDefaultModel).not.toHaveBeenCalled()
  })

  it("auto-opens once on an untouched OSS workspace even after auto-install", () => {
    mockSearchParams = new URLSearchParams()
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(mockRouterReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/agents?setup=model",
      { scroll: false }
    )
  })

  it("waits for the /workspaces/<id> landing redirect before auto-opening and only marks seen once ?setup= is observed", () => {
    mockPathname = "/workspaces/ws-1"
    mockSearchParams = new URLSearchParams()
    const { rerender } = render(<SetupTracecatDialog workspaceId="ws-1" />)

    // While on the transient workspace index route, do not race or burn localStorage.
    expect(mockRouterReplace).not.toHaveBeenCalled()
    expect(window.localStorage.getItem("tracecat:setup-seen:ws-1")).toBeNull()

    // After landing redirect finishes on /chat, auto-open fires without burning seen yet.
    mockPathname = "/workspaces/ws-1/chat"
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)
    expect(mockRouterReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/chat?setup=model",
      { scroll: false }
    )
    expect(window.localStorage.getItem("tracecat:setup-seen:ws-1")).toBeNull()

    // Once ?setup=model actually lands in the URL, mark seen.
    mockSearchParams = new URLSearchParams("setup=model")
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)
    expect(window.localStorage.getItem("tracecat:setup-seen:ws-1")).toBe("1")

    // Closing the dialog removes ?setup= and must not auto-open again.
    mockRouterReplace.mockReset()
    mockSearchParams = new URLSearchParams()
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)
    expect(mockRouterReplace).not.toHaveBeenCalled()
  })

  it("does not auto-open on multi-tenant deployments", () => {
    mockAppInfo = { ee_multi_tenant: true }
    mockSearchParams = new URLSearchParams()
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(mockRouterReplace).not.toHaveBeenCalled()
  })

  it("does not auto-open on an existing upgraded workspace when pack is neither installed nor auto-installable", () => {
    mockSearchParams = new URLSearchParams()
    mockBundle = {
      ...baseBundle(false),
      install: {
        installed: false,
        installed_version: null,
        available_version: "0.1.0",
        can_auto_install: false,
        has_managed_target: false,
        collisions: [],
        agent_ids: {},
        skill_ids: {},
        workflow_ids: {},
        table_ids: {},
      },
    }
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(mockRouterReplace).not.toHaveBeenCalled()
  })

  it("does not show the Add built-in resources banner on the done step", () => {
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(true),
      install: {
        installed: false,
        agent_ids: {},
        skill_ids: {},
        table_ids: {},
      },
    }
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("Activated resources")).toBeInTheDocument()
    expect(screen.queryByText("Add built-in resources")).not.toBeInTheDocument()
  })

  it("shows clear org-admin guidance instead of a broken form for non-admin workspace users", () => {
    mockOrgScopes = ["agent:read"]
    mockSearchParams = new URLSearchParams("setup=model")
    mockBundle = baseBundle(false)

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.getByText("Organization admin permission required")
    ).toBeInTheDocument()
    expect(
      screen.getByText(/Ask an organization admin to add model provider/i)
    ).toBeInTheDocument()
    expect(
      screen.queryByPlaceholderText("Enter your api key")
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Check again" })
    ).toBeInTheDocument()
  })

  it("renders a Try <agent> chat link per ready builtin agent with its starter prompt and leaves not-ready agents in the list", () => {
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(true),
      agents: [
        {
          slug: "tc-identity-agent",
          name: "Identity agent",
          description: "Investigates identity alerts.",
          starter_prompt: "Check recent suspicious sign-ins.",
          installed: true,
          ready: true,
          slots: [],
          missing_slots: [],
          needs_model: false,
        },
        {
          slug: "tc-detection-agent",
          name: "Detection agent",
          description: "Triages SIEM alerts.",
          starter_prompt: "Summarize recent alerts.",
          installed: true,
          ready: false,
          slots: [
            {
              category: "siem",
              category_name: "SIEM",
              required: true,
              active_skills: [],
              connections: ["Splunk"],
            },
          ],
          missing_slots: ["siem"],
          needs_model: false,
        },
      ],
      install: {
        installed: true,
        agent_ids: {
          "tc-identity-agent": "11111111-1111-1111-1111-111111111111",
          "tc-detection-agent": "22222222-2222-2222-2222-222222222222",
        },
        skill_ids: {},
        table_ids: {},
      },
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    const tryIdentity = screen.getByRole("link", {
      name: /Try Identity agent/i,
    })
    expect(tryIdentity).toHaveAttribute(
      "href",
      "/workspaces/ws-1/chat?preset=11111111-1111-1111-1111-111111111111&prompt=Check+recent+suspicious+sign-ins."
    )
    expect(
      screen.queryByRole("link", { name: /Try Detection agent/i })
    ).not.toBeInTheDocument()
    expect(screen.getByText("Detection agent")).toBeInTheDocument()
    expect(screen.getByText("Not ready")).toBeInTheDocument()
    expect(screen.getByText("Connect a SIEM")).toBeInTheDocument()
  })

  it("renders vendor logos, Active/Inactive skill status with reasons, and Ready/Not ready agent reasons", () => {
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(false),
      categories: [
        { id: "siem", name: "SIEM" },
        { id: "identity", name: "Identity" },
      ],
      connections: [
        {
          id: "okta",
          name: "Okta",
          category: "identity",
          namespace: "tools.okta",
          status: "connected",
          auth: [],
          settings_variable: "okta",
          settings: [],
        },
        {
          id: "custom_siem",
          name: "Custom SIEM",
          category: "siem",
          namespace: "tools.unknown_vendor",
          status: "not_connected",
          auth: [],
          settings_variable: null,
          settings: [],
        },
      ],
      skills: [
        {
          slug: "tc-identity-okta",
          description: "Read Okta events.",
          category: "identity",
          connection: "okta",
          tools: [],
          active: true,
        },
        {
          slug: "tc-siem-custom",
          description: "Query custom SIEM.",
          category: "siem",
          connection: "custom_siem",
          tools: [],
          active: false,
        },
      ],
      agents: [
        {
          slug: "tc-identity-agent",
          name: "Identity agent",
          description: "Investigates identity alerts.",
          starter_prompt: "Check sign-ins.",
          installed: true,
          ready: false,
          slots: [
            {
              category: "identity",
              category_name: "Identity",
              required: true,
              active_skills: ["tc-identity-okta"],
              connections: ["Okta"],
            },
          ],
          missing_slots: [],
          needs_model: true,
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("Choose a model")).toBeInTheDocument()
    expect(screen.getByText("Connect tools")).toBeInTheDocument()
    expect(screen.getByText("Review activated resources")).toBeInTheDocument()
    expect(
      screen.getByText("1 skill active · 0 agents ready")
    ).toBeInTheDocument()
    expect(screen.getByText("Not active yet")).toBeInTheDocument()
    expect(screen.getByText("Inactive")).toBeInTheDocument()
    expect(screen.getByText("Connect Custom SIEM")).toBeInTheDocument()
    expect(screen.getByText("Not ready")).toBeInTheDocument()
    expect(screen.getByText("Needs a model")).toBeInTheDocument()
    expect(
      screen.getAllByTestId("vendor-logo-tools.okta").length
    ).toBeGreaterThan(0)
    expect(screen.getByText("CS")).toBeInTheDocument()
  })

  it("renders collision banner inside onboarding and retries install on click", () => {
    mockOrgScopes = [
      "agent:create",
      "agent:update",
      "table:create",
      "workflow:create",
    ]
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(true),
      install: {
        installed: false,
        installed_version: null,
        available_version: "0.1.0",
        has_managed_target: false,
        collisions: [
          {
            resource_type: "table",
            identity: "tc_devices",
            display_name: "tc_devices",
            local_id: "tbl-42",
          },
        ],
        agent_ids: {},
        skill_ids: {},
        table_ids: {},
      },
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.getByText("Built-in resources are blocked by a name conflict")
    ).toBeInTheDocument()
    expect(screen.getByText("tc_devices")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Retry install" }))
    expect(mockInstallContentPack).toHaveBeenCalledTimes(1)
  })

  it("offers to enable offline built-in workflow schedules in the done step", () => {
    mockOrgScopes = ["agent:update", "schedule:update"]
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(true),
      connections: [
        {
          id: "crowdstrike",
          name: "CrowdStrike Falcon",
          category: "edr",
          namespace: "tools.crowdstrike",
          status: "connected",
          auth: [],
        },
        {
          id: "sentinel_one",
          name: "SentinelOne",
          category: "edr",
          namespace: "tools.sentinel_one",
          status: "not_connected",
          auth: [],
        },
      ],
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          description: "Syncs endpoints into tc_devices.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          missing_connections: [],
          writes_tables: ["tc_devices"],
          schedules: [
            { id: "sch-cs-1", status: "offline", every_seconds: 3600 },
          ],
          online: false,
        },
        {
          alias: "tc_inventory_sentinelone",
          title: "SentinelOne device inventory",
          description: "Syncs endpoints into tc_devices.",
          installed: true,
          active: false,
          ready: false,
          requires: ["sentinel_one"],
          missing_connections: ["sentinel_one"],
          writes_tables: ["tc_devices"],
          schedules: [],
          online: false,
        },
      ],
      install: {
        installed: true,
        agent_ids: {},
        skill_ids: {},
        workflow_ids: {
          tc_inventory_crowdstrike: "wf-cs-1",
          tc_inventory_sentinelone: "wf-s1-1",
        },
        table_ids: {},
      },
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("CrowdStrike device inventory")).toBeInTheDocument()
    expect(screen.getByText("SentinelOne device inventory")).toBeInTheDocument()
    expect(screen.getByText("Connect SentinelOne")).toBeInTheDocument()
    expect(screen.getByText("Enable inventory schedules")).toBeInTheDocument()

    fireEvent.click(
      screen.getByRole("button", {
        name: "Enable CrowdStrike device inventory (Every hour)",
      })
    )
    expect(mockSetWorkflowScheduleStatus).toHaveBeenCalledWith({
      scheduleId: "sch-cs-1",
      status: "online",
    })
  })

  it("lists affected online built-in workflows before disconnecting a connected vendor", async () => {
    mockOrgScopes = ["agent:update", "secret:delete"]
    mockSearchParams = new URLSearchParams("setup=tools&connect=crowdstrike")
    mockBundle = {
      ...baseBundle(true),
      connections: [
        {
          id: "crowdstrike",
          name: "CrowdStrike Falcon",
          category: "edr",
          namespace: "tools.crowdstrike",
          status: "connected",
          auth: [
            {
              id: "api_client",
              name: "API client",
              kind: "secret",
              secret: "crowdstrike",
              keys: ["CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"],
              satisfied: true,
            },
          ],
        },
      ],
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          online: true,
          schedules: [{ id: "sch-1", status: "online", every_seconds: 3600 }],
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }))
    expect(
      screen.getByText(
        "Online built-in workflows that will become unavailable:"
      )
    ).toBeInTheDocument()
    expect(screen.getByText("CrowdStrike device inventory")).toBeInTheDocument()

    const confirmButtons = screen.getAllByRole("button", { name: "Disconnect" })
    fireEvent.click(confirmButtons[confirmButtons.length - 1])
    await waitFor(() => {
      expect(mockDisconnectConnection).toHaveBeenCalledTimes(1)
    })
  })

  it("shows Configured and Last test separately in the tools list even when the last test failed", () => {
    mockSearchParams = new URLSearchParams("setup=tools")
    mockBundle = {
      ...baseBundle(true),
      categories: [{ id: "identity", name: "Identity" }],
      connections: [
        {
          id: "okta",
          name: "Okta",
          category: "identity",
          namespace: "tools.okta",
          status: "connected",
          auth: [
            {
              id: "api_token",
              name: "API token",
              kind: "secret",
              secret: "okta",
              keys: ["OKTA_API_TOKEN"],
              satisfied: true,
            },
          ],
          last_test: {
            connection_id: "okta",
            outcome: "auth_failed",
            definitive_auth_failure: true,
            http_status: 401,
            message: "Okta rejected these credentials (HTTP 401).",
            tested_at: "2026-12-06T12:00:00Z",
          },
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("Configured")).toBeInTheDocument()
    expect(screen.getByText("Last test: Auth failed")).toBeInTheDocument()
  })

  it("tests credentials on demand and asks 'Save anyway?' on a definitive 401/403", async () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
    const oktaConnection = {
      id: "okta",
      name: "Okta",
      category: "identity",
      namespace: "tools.okta",
      status: "not_connected" as const,
      settings_variable: "okta",
      settings: [
        {
          key: "base_url",
          name: "Okta domain",
          placeholder: "https://example.okta.com",
          required: true,
          is_set: false,
        },
      ],
      auth: [
        {
          id: "api_token",
          name: "API token",
          kind: "secret" as const,
          secret: "okta",
          keys: ["OKTA_API_TOKEN"],
          satisfied: false,
        },
      ],
    }
    mockBundle = {
      ...baseBundle(true),
      connections: [oktaConnection],
    }
    mockRefetchBundle.mockResolvedValue({
      data: {
        ...mockBundle,
        connections: [{ ...oktaConnection, status: "connected" }],
      },
    })
    mockTestConnection.mockResolvedValue({
      connection_id: "okta",
      outcome: "auth_failed",
      definitive_auth_failure: true,
      http_status: 401,
      message:
        "Okta rejected these credentials (HTTP 401). Check your credentials and permissions.",
      tested_at: "2026-12-06T12:00:00Z",
    })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.change(screen.getByPlaceholderText("https://example.okta.com"), {
      target: { value: "https://acme.okta.com" },
    })
    fireEvent.change(screen.getByPlaceholderText("Value"), {
      target: { value: "bad-token" },
    })

    // Standalone "Test connection" runs an unsaved draft probe.
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }))
    await waitFor(() => {
      expect(mockTestConnection).toHaveBeenCalledWith({
        connectionId: "okta",
        requestBody: {
          auth_id: "api_token",
          secret_values: { OKTA_API_TOKEN: "bad-token" },
          setting_values: { base_url: "https://acme.okta.com" },
          persist: false,
        },
      })
    })
    expect(screen.getByText("Auth failed")).toBeInTheDocument()

    // Clicking save triggers the pre-save check and asks "Save anyway?" on 401.
    fireEvent.click(screen.getByRole("button", { name: "Create credential" }))
    await waitFor(() => {
      expect(screen.getByText("Save anyway?")).toBeInTheDocument()
    })
    expect(mockSaveConnection).not.toHaveBeenCalled()

    // Clicking "Edit credentials" cancels without saving.
    fireEvent.click(screen.getByRole("button", { name: "Edit credentials" }))
    await waitFor(() => {
      expect(screen.queryByText("Save anyway?")).not.toBeInTheDocument()
    })
    expect(mockSaveConnection).not.toHaveBeenCalled()

    // Trying save again and confirming "Save anyway" writes credentials and persists last_test.
    fireEvent.click(screen.getByRole("button", { name: "Create credential" }))
    await waitFor(() => {
      expect(screen.getByText("Save anyway?")).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole("button", { name: "Save anyway" }))

    await waitFor(() => {
      expect(mockSaveConnection).toHaveBeenCalledTimes(1)
    })
    await waitFor(() => {
      expect(mockTestConnection).toHaveBeenCalledWith({
        connectionId: "okta",
        requestBody: {
          auth_id: "api_token",
          persist: true,
        },
      })
    })
    await waitFor(() => {
      expect(screen.getByText("Okta configured")).toBeInTheDocument()
    })
    expect(screen.getByText(/Last test: Auth failed/)).toBeInTheDocument()
  })

  it("saves without blocking when the advisory test hits a non-definitive network error", async () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
    const oktaConnection = {
      id: "okta",
      name: "Okta",
      category: "identity",
      namespace: "tools.okta",
      status: "not_connected" as const,
      settings_variable: "okta",
      settings: [
        {
          key: "base_url",
          name: "Okta domain",
          placeholder: "https://example.okta.com",
          required: true,
          is_set: false,
        },
      ],
      auth: [
        {
          id: "api_token",
          name: "API token",
          kind: "secret" as const,
          secret: "okta",
          keys: ["OKTA_API_TOKEN"],
          satisfied: false,
        },
      ],
    }
    mockBundle = {
      ...baseBundle(true),
      connections: [oktaConnection],
    }
    mockRefetchBundle.mockResolvedValue({
      data: {
        ...mockBundle,
        connections: [{ ...oktaConnection, status: "connected" }],
      },
    })
    mockTestConnection.mockResolvedValue({
      connection_id: "okta",
      outcome: "error",
      definitive_auth_failure: false,
      http_status: null,
      message: "Timed out reaching Okta.",
      tested_at: "2026-12-06T12:00:00Z",
    })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.change(screen.getByPlaceholderText("https://example.okta.com"), {
      target: { value: "https://acme.okta.com" },
    })
    fireEvent.change(screen.getByPlaceholderText("Value"), {
      target: { value: "good-token" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Create credential" }))

    await waitFor(() => {
      expect(mockSaveConnection).toHaveBeenCalledTimes(1)
    })
    expect(screen.queryByText("Save anyway?")).not.toBeInTheDocument()
    // Should not repeat a timed-out outbound call post-save.
    expect(mockTestConnection).toHaveBeenCalledTimes(1)
    await waitFor(() => {
      expect(screen.getByText("Okta configured")).toBeInTheDocument()
    })
    expect(screen.getByText(/Last test: Error/)).toBeInTheDocument()
  })

  it("allows rotating a single key on a configured multi-key vendor secret", () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=crowdstrike")
    mockBundle = {
      ...baseBundle(true),
      connections: [
        {
          id: "crowdstrike",
          name: "CrowdStrike Falcon",
          category: "edr",
          namespace: "tools.crowdstrike",
          status: "connected",
          auth: [
            {
              id: "api_client",
              name: "API client",
              kind: "secret",
              secret: "crowdstrike",
              keys: ["CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"],
              missing_keys: [],
              satisfied: true,
            },
          ],
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    const secretInputs = screen.getAllByPlaceholderText(
      "Leave blank to keep the current value"
    )
    expect(secretInputs).toHaveLength(2)

    // Enter only 1 of 2 keys (rotating client secret while keeping client ID).
    fireEvent.change(secretInputs[1], {
      target: { value: "rotated-client-secret" },
    })

    expect(
      screen.getByRole("button", { name: "Test connection" })
    ).toBeEnabled()
    expect(
      screen.getByRole("button", { name: "Update credential" })
    ).toBeEnabled()
  })
})
