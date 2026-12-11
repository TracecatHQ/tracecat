/**
 * @jest-environment jsdom
 */

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import userEvent from "@testing-library/user-event"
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
let mockBuiltinFlagOn = true
let mockBundle: ContentPackRead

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
  useRouter: () => ({ replace: mockRouterReplace }),
  usePathname: () => mockPathname,
  useSearchParams: () => mockSearchParams,
}))

jest.mock("@/client", () => ({
  $WebhookMethod: { enum: ["GET", "POST"] },
  $WebhookStatus: { enum: ["online", "offline"] },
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

jest.mock("@/components/ui/select", () => {
  const React = jest.requireActual<typeof import("react")>("react")
  const SelectChangeContext = React.createContext<
    ((value: string) => void) | undefined
  >(undefined)
  return {
    Select: ({
      value,
      onValueChange,
      children,
    }: {
      value?: string
      onValueChange?: (value: string) => void
      children: ReactNode
    }) => (
      <SelectChangeContext.Provider value={onValueChange}>
        <div data-testid="select" data-value={value}>
          {children}
          <button
            type="button"
            data-testid="select-trigger-change"
            onClick={() => onValueChange?.(value ?? "")}
          />
        </div>
      </SelectChangeContext.Provider>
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
    SelectItem: ({
      value,
      children,
    }: {
      value: string
      children: ReactNode
    }) => {
      const onValueChange = React.useContext(SelectChangeContext)
      return (
        <div
          role="option"
          data-value={value}
          onClick={() => onValueChange?.(value)}
        >
          {children}
        </div>
      )
    },
  }
})

jest.mock("@/hooks/use-content-pack", () => ({
  ...jest.requireActual("@/hooks/use-content-pack"),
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
const MOCK_MODEL = {
  id: "cat-1",
  custom_provider_id: null,
  organization_id: null,
  model_provider: "openai",
  model_name: "gpt-5.4",
  model_metadata: null,
  lifecycle: null,
}
let mockWorkspaceModels: Array<typeof MOCK_MODEL> = []
let mockDefaultCatalogId: string | null = null
let mockProviderCredentialConfigLoading = false
let mockOrgScopes: string[] = [
  "agent:update",
  "agent:read",
  "secret:create",
  "secret:update",
  "variable:create",
  "variable:update",
  "secret:read",
  "secret:delete",
  "integration:update",
]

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
    providerConfigLoading: mockProviderCredentialConfigLoading,
    providerConfigError: null,
  }),
  useModelProvidersStatus: () => ({ providersStatus: MOCK_PROVIDERS_STATUS }),
  useWorkspaceAgentModels: () => ({
    models: mockWorkspaceModels,
    defaultCatalogId: mockDefaultCatalogId,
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
    mockBuiltinFlagOn = true
    mockProviderCredentialConfigLoading = false
    mockWorkspaceModels = []
    mockDefaultCatalogId = null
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
    mockOrgScopes = [
      "agent:update",
      "agent:read",
      "secret:create",
      "secret:update",
      "variable:create",
      "variable:update",
      "secret:read",
      "secret:delete",
      "integration:update",
    ]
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

  it("does not render or auto-open when the built-in pack flag is off", () => {
    mockBuiltinFlagOn = false
    mockSearchParams = new URLSearchParams()

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    expect(mockRouterReplace).not.toHaveBeenCalled()
  })

  it("saves provider credentials inline, sets the default model, and continues without putting credentials in the URL", async () => {
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    const apiKeyInput = screen.getByPlaceholderText("Enter your api key")
    expect(apiKeyInput).toHaveAttribute("type", "password")
    const submitButtons = screen
      .getAllByRole("button")
      .filter((button) => button.getAttribute("type") === "submit")
    expect(submitButtons).toHaveLength(1)
    expect(submitButtons[0]).toHaveTextContent("Save and continue")
    expect(submitButtons[0]).toHaveAttribute(
      "form",
      "setup-tracecat-model-credentials"
    )
    expect(
      screen.queryByRole("button", { name: "Save credentials" })
    ).not.toBeInTheDocument()

    fireEvent.change(apiKeyInput, {
      target: { value: "sk-test-secret-value-123" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save and continue" }))

    await waitFor(() => {
      expect(mockAgentCreateProviderCredentials).toHaveBeenCalledWith({
        requestBody: {
          provider: "openai",
          credentials: { OPENAI_API_KEY: "sk-test-secret-value-123" },
          auth_method: "api_key",
        },
      })
    })
    expect(mockUpdateDefaultModel).toHaveBeenCalledWith("cat-1")
    await waitFor(() => {
      expect(mockRefetchBundle).toHaveBeenCalled()
      expect(mockRouterReplace).toHaveBeenCalledWith(
        "/workspaces/ws-1/agents?setup=tools",
        { scroll: false }
      )
    })
    for (const call of mockRouterReplace.mock.calls) {
      expect(String(call[0])).not.toContain("sk-test-secret-value-123")
    }
  })

  it("keeps Save and continue disabled until provider configuration is ready", async () => {
    mockProviderCredentialConfigLoading = true
    const { rerender } = render(<SetupTracecatDialog workspaceId="ws-1" />)

    const saveButton = screen.getByRole("button", {
      name: "Save and continue",
    })
    expect(saveButton).toBeDisabled()

    mockProviderCredentialConfigLoading = false
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)
    await waitFor(() => expect(saveButton).toBeEnabled())
  })

  it("collapses the provider form after selecting a ready default model", async () => {
    mockWorkspaceModels = [MOCK_MODEL]
    mockRefetchBundle.mockResolvedValue({ data: baseBundle(true) })
    const user = userEvent.setup()
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    await user.click(screen.getByRole("option", { name: /gpt-5.4/ }))

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Continue" })
      ).toBeInTheDocument()
      expect(
        screen.queryByRole("button", { name: "Save and continue" })
      ).not.toBeInTheDocument()
    })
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
    fireEvent.click(screen.getByRole("button", { name: "Save and continue" }))

    await waitFor(() => {
      expect(mockAgentCreateProviderCredentials).toHaveBeenCalled()
      expect(mockRefetchBundle).toHaveBeenCalled()
    })
    expect(mockUpdateDefaultModel).not.toHaveBeenCalled()
  })

  it("stays on the model step when saved credentials do not make a model ready", async () => {
    mockBundle = baseBundle(false)
    mockGetWorkspaceModels.mockResolvedValue({
      items: [],
      default_catalog_id: null,
      has_org_default: false,
      workspace_subset_disabled: false,
    })
    mockRefetchBundle.mockResolvedValue({ data: baseBundle(false) })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.change(screen.getByPlaceholderText("Enter your api key"), {
      target: { value: "synthetic-provider-key" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save and continue" }))

    await waitFor(() => {
      expect(mockRefetchBundle).toHaveBeenCalled()
    })
    expect(
      screen.getByRole("button", { name: "Save and continue" })
    ).toBeInTheDocument()
    expect(mockRouterReplace).not.toHaveBeenCalled()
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

  it("does not auto-open on a workspace where the pack is not installed", () => {
    mockSearchParams = new URLSearchParams()
    mockBundle = {
      ...baseBundle(false),
      install: {
        installed: false,
        installed_version: null,
        available_version: "0.1.0",
        has_managed_target: false,
        agent_ids: {},
        skill_ids: {},
        workflow_ids: {},
        table_ids: {},
      },
    }
    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(mockRouterReplace).not.toHaveBeenCalled()
  })

  it("points to the Library page when the pack is not installed", () => {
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

    expect(screen.getByText("Nothing activated yet.")).toBeInTheDocument()
    expect(screen.queryByText(/Connected:/)).not.toBeInTheDocument()
    expect(
      screen.queryByText(/Install them from the Library page/)
    ).not.toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Open Library" })).toHaveAttribute(
      "href",
      "/workspaces/ws-1/library"
    )
    expect(
      screen.queryByRole("button", { name: /schedule/i })
    ).not.toBeInTheDocument()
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

  it("renders activated resource rows and a Try link for ready installed agents", () => {
    mockSearchParams = new URLSearchParams("setup=done")
    mockBundle = {
      ...baseBundle(true),
      skills: [
        {
          slug: "tc-edr-hosts",
          title: "EDR hosts",
          description: "Retrieve endpoint hosts.",
          category: "edr",
          connection: "crowdstrike",
          tools: [],
          active: true,
        },
      ],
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
      workflows: [
        {
          alias: "tc-edr-inventory",
          title: "EDR inventory",
          description: "Sync endpoint inventory.",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          online: false,
        },
      ],
      install: {
        installed: true,
        agent_ids: {
          "tc-identity-agent": "11111111-1111-1111-1111-111111111111",
          "tc-detection-agent": "22222222-2222-2222-2222-222222222222",
        },
        skill_ids: { "tc-edr-hosts": "skill-1" },
        workflow_ids: { "tc-edr-inventory": "workflow-1" },
        table_ids: {},
      },
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    const table = screen.getByRole("table", { name: "Activated resources" })
    const rows = within(table).getAllByRole("row").slice(1)
    expect(
      rows.map((row) => within(row).getAllByRole("cell")[0].textContent?.trim())
    ).toEqual(["Agent", "Workflow", "Skill"])
    expect(within(table).getByText("Identity agent")).toBeInTheDocument()
    expect(within(table).getByText("EDR inventory")).toBeInTheDocument()
    expect(within(table).getByText("EDR hosts")).toBeInTheDocument()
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
    expect(screen.queryByText(/Connected:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Nothing connected yet/)).not.toBeInTheDocument()
    expect(screen.queryByText(/1 agent ready/)).not.toBeInTheDocument()
  })

  it.each([
    { scopes: ["secret:delete"], required: true },
    { scopes: ["secret:read", "secret:delete"], required: false },
  ])(
    "requires both secret read and delete scopes to disconnect a secret connection",
    ({ scopes, required }) => {
      mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
      mockOrgScopes = scopes
      const connection: ContentPackRead["connections"][number] = {
        ...baseBundle(true).connections[0],
        status: "connected",
        auth: [
          {
            id: "api_client",
            name: "API client",
            kind: "secret",
            secret: "okta",
            keys: ["CLIENT_ID"],
            missing_keys: [],
            satisfied: true,
          },
        ],
      }
      mockBundle = { ...baseBundle(true), connections: [connection] }

      render(<SetupTracecatDialog workspaceId="ws-1" />)

      const disconnect = screen.queryByRole("button", { name: "Disconnect" })
      if (required) {
        expect(disconnect).not.toBeInTheDocument()
      } else {
        expect(disconnect).toBeInTheDocument()
      }
    }
  )

  it.each([
    { scopes: ["secret:read", "secret:delete"], required: true },
    {
      scopes: ["secret:read", "secret:delete", "integration:update"],
      required: false,
    },
  ])(
    "requires integration update in addition to secret scopes for mixed auth",
    ({ scopes, required }) => {
      mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
      mockOrgScopes = scopes
      const connection: ContentPackRead["connections"][number] = {
        ...baseBundle(true).connections[0],
        status: "connected",
        auth: [
          {
            id: "api_client",
            name: "API client",
            kind: "secret",
            secret: "okta",
            keys: ["CLIENT_ID"],
            missing_keys: [],
            satisfied: true,
          },
          {
            id: "oauth",
            name: "OAuth",
            kind: "oauth",
            provider_id: "okta",
            keys: [],
            missing_keys: [],
            satisfied: true,
          },
        ],
      }
      mockBundle = { ...baseBundle(true), connections: [connection] }

      render(<SetupTracecatDialog workspaceId="ws-1" />)

      const disconnect = screen.queryByRole("button", { name: "Disconnect" })
      if (required) {
        expect(disconnect).not.toBeInTheDocument()
      } else {
        expect(disconnect).toBeInTheDocument()
      }
    }
  )

  it("requires integration:update to disconnect a satisfied OAuth auth", () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
    mockOrgScopes = []
    const connection: ContentPackRead["connections"][number] = {
      ...baseBundle(true).connections[0],
      status: "connected",
      auth: [
        {
          id: "oauth",
          name: "OAuth",
          kind: "oauth",
          provider_id: "okta",
          keys: [],
          missing_keys: [],
          satisfied: true,
        },
      ],
    }
    mockBundle = { ...baseBundle(true), connections: [connection] }

    const { rerender } = render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.queryByRole("button", { name: "Disconnect" })
    ).not.toBeInTheDocument()

    mockOrgScopes = ["integration:update"]
    rerender(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.getByRole("button", { name: "Disconnect" })
    ).toBeInTheDocument()
  })

  it("allows disconnecting a partially configured secret with both secret scopes", () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
    mockOrgScopes = ["secret:read", "secret:delete"]
    const connection: ContentPackRead["connections"][number] = {
      ...baseBundle(true).connections[0],
      status: "incomplete",
      auth: [
        {
          id: "api_client",
          name: "API client",
          kind: "secret",
          secret: "okta",
          keys: ["CLIENT_ID", "CLIENT_SECRET"],
          missing_keys: ["CLIENT_SECRET"],
          satisfied: false,
        },
      ],
    }
    mockBundle = { ...baseBundle(true), connections: [connection] }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.getByRole("button", { name: "Disconnect" })
    ).toBeInTheDocument()
  })

  it("shows status only in the tools list without all four connection scopes", () => {
    mockSearchParams = new URLSearchParams("setup=tools")
    mockOrgScopes = ["secret:create", "secret:update", "variable:create"]
    mockBundle = baseBundle(true)

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("Not configured")).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Connect" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Configure" })
    ).not.toBeInTheDocument()
  })

  it("hides test and save actions without all four connection scopes", () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=okta")
    mockOrgScopes = ["secret:create", "secret:update", "variable:create"]
    mockBundle = {
      ...baseBundle(true),
      connections: [
        {
          ...baseBundle(true).connections[0],
          auth: [
            {
              id: "api_token",
              name: "API token",
              kind: "secret",
              secret: "okta",
              keys: ["OKTA_API_TOKEN"],
              missing_keys: ["OKTA_API_TOKEN"],
              satisfied: false,
            },
          ],
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(
      screen.queryByRole("button", { name: "Test connection" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Create credential" })
    ).not.toBeInTheDocument()
  })

  it("lists affected online built-in workflows before disconnecting a connected vendor", async () => {
    mockOrgScopes = ["agent:update", "secret:read", "secret:delete"]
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
      screen.getByText("Online built-in workflows that use CrowdStrike Falcon:")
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

  it("tests a partial secret rotation with only the changed secret values", async () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=crowdstrike")
    const connection = {
      id: "crowdstrike",
      name: "CrowdStrike Falcon",
      category: "edr",
      namespace: "tools.crowdstrike",
      status: "connected" as const,
      auth: [
        {
          id: "api_client",
          name: "API client",
          kind: "secret" as const,
          secret: "crowdstrike",
          keys: ["CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"],
          satisfied: true,
          missing_keys: [],
        },
      ],
      settings: [
        {
          key: "base_url",
          name: "API base URL",
          required: true,
          is_set: true,
        },
      ],
    }
    mockBundle = { ...baseBundle(true), connections: [connection] }
    mockTestConnection.mockResolvedValue({
      connection_id: "crowdstrike",
      outcome: "ok",
      definitive_auth_failure: false,
      http_status: 200,
      message: "Connected.",
      tested_at: "2026-12-06T12:00:00Z",
    })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    const clientSecretLabel = screen.getByText("CROWDSTRIKE_CLIENT_SECRET")
    const clientSecretField = clientSecretLabel.parentElement
    expect(clientSecretField).not.toBeNull()
    fireEvent.change(
      within(clientSecretField as HTMLElement).getByPlaceholderText(
        "Leave blank to keep the current value"
      ),
      { target: { value: "rotated-client-secret" } }
    )
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }))

    await waitFor(() => {
      expect(mockTestConnection).toHaveBeenCalledWith({
        connectionId: "crowdstrike",
        requestBody: {
          auth_id: "api_client",
          secret_values: {
            CROWDSTRIKE_CLIENT_SECRET: "rotated-client-secret",
          },
          setting_values: {},
          persist: false,
        },
      })
    })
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
    expect(screen.queryByText(/Last test:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Activated:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Now ready:/)).not.toBeInTheDocument()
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
    const pendingSkill = {
      slug: "tc-okta-users",
      title: "Okta users",
      description: "Retrieve Okta users.",
      category: "identity",
      connection: "okta",
      tools: [],
      active: false,
    }
    mockBundle = {
      ...baseBundle(true),
      connections: [oktaConnection],
      skills: [pendingSkill],
    }
    mockRefetchBundle.mockResolvedValue({
      data: {
        ...mockBundle,
        connections: [{ ...oktaConnection, status: "connected" }],
        skills: [{ ...pendingSkill, active: true }],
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
    expect(
      screen.getByRole("table", { name: "Activated resources" })
    ).toBeInTheDocument()
    expect(screen.getByText("Okta users")).toBeInTheDocument()
    expect(screen.getByRole("img", { name: "Active" })).toBeInTheDocument()
    expect(screen.queryByText(/Last test:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Activated:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Now ready:/)).not.toBeInTheDocument()
  })

  it("does not report 'Not configured' as the last test when no live test ran", async () => {
    mockSearchParams = new URLSearchParams("setup=tools&connect=splunk")
    const splunkConnection = {
      id: "splunk",
      name: "Splunk",
      category: "siem",
      namespace: "tools.splunk",
      status: "not_connected" as const,
      settings_variable: "splunk",
      settings: [
        {
          key: "base_url",
          name: "Splunk URL",
          placeholder: "https://splunk.example.com:8089",
          required: true,
          is_set: false,
        },
      ],
      auth: [
        {
          id: "api_key",
          name: "API key",
          kind: "secret" as const,
          secret: "splunk",
          keys: ["SPLUNK_API_KEY"],
          satisfied: false,
        },
      ],
    }
    mockBundle = {
      ...baseBundle(true),
      connections: [splunkConnection],
    }
    mockRefetchBundle.mockResolvedValue({
      data: {
        ...mockBundle,
        connections: [
          { ...splunkConnection, status: "connected", last_test: null },
        ],
      },
    })
    mockTestConnection.mockResolvedValue({
      connection_id: "splunk",
      outcome: "not_configured",
      definitive_auth_failure: false,
      http_status: null,
      message: "Splunk is not configured.",
      tested_at: "2026-12-06T12:00:00Z",
    })

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    fireEvent.change(
      screen.getByPlaceholderText("https://splunk.example.com:8089"),
      { target: { value: "https://splunk.acme.test:8089" } }
    )
    fireEvent.change(screen.getByPlaceholderText("Value"), {
      target: { value: "good-key" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Create credential" }))

    await waitFor(() => {
      expect(screen.getByText("Splunk configured")).toBeInTheDocument()
    })
    expect(mockSaveConnection).toHaveBeenCalledTimes(1)
    expect(
      screen.queryByText(/Last test: Not configured/)
    ).not.toBeInTheDocument()
    expect(screen.queryByText(/Last test:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Activated:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Now ready:/)).not.toBeInTheDocument()
    expect(
      screen.queryByText(/Splunk is not configured/)
    ).not.toBeInTheDocument()
  })

  it("shows 'Last test: Not run' for a configured vendor that was never tested", () => {
    mockSearchParams = new URLSearchParams("setup=tools")
    mockBundle = {
      ...baseBundle(true),
      categories: [{ id: "siem", name: "SIEM" }],
      connections: [
        {
          id: "splunk",
          name: "Splunk",
          category: "siem",
          namespace: "tools.splunk",
          status: "connected",
          auth: [
            {
              id: "api_key",
              name: "API key",
              kind: "secret",
              secret: "splunk",
              keys: ["SPLUNK_API_KEY"],
              satisfied: true,
            },
          ],
          last_test: null,
        },
      ],
    }

    render(<SetupTracecatDialog workspaceId="ws-1" />)

    expect(screen.getByText("Configured")).toBeInTheDocument()
    expect(screen.getByText("Last test: Not run")).toBeInTheDocument()
    expect(screen.queryByText(/Not configured/)).not.toBeInTheDocument()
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
