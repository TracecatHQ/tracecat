import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { WorkloadIdentitySetupRead } from "@/client"
import { AgentCredentialsForm } from "@/components/organization/org-agent-credentials-dialog"

const mockCreateProviderCredentials = jest.fn()
const mockUpdateProviderCredentials = jest.fn()
const mockInvalidateQueries = jest.fn()

jest.mock("@/client", () => ({
  agentCreateProviderCredentials: (...args: unknown[]) =>
    mockCreateProviderCredentials(...args),
  agentUpdateProviderCredentials: (...args: unknown[]) =>
    mockUpdateProviderCredentials(...args),
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({
    invalidateQueries: mockInvalidateQueries,
  }),
}))

jest.mock("@/components/copy-button", () => ({
  CopyButton: ({ value }: { value: string }) => (
    <button type="button" data-copy-value={value}>
      Copy
    </button>
  ),
}))

jest.mock("@/components/ui/tabs", () => ({
  Tabs: ({
    value,
    onValueChange,
    children,
  }: {
    value: string
    onValueChange: (next: string) => void
    children: React.ReactNode
  }) => (
    <div data-testid="auth-tabs" data-value={value}>
      <button type="button" onClick={() => onValueChange("api_key")}>
        Switch to API key
      </button>
      <button type="button" onClick={() => onValueChange("workload_identity")}>
        Switch to Workload identity
      </button>
      {children}
    </div>
  ),
  TabsList: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  TabsTrigger: ({ children }: { children: React.ReactNode }) => (
    <span>{children}</span>
  ),
}))

const OPENAI_PROVIDER_CONFIG = {
  provider: "openai",
  label: "OpenAI",
  supports_workload_identity: true,
  auth_method: "api_key" as const,
  fields: [
    {
      key: "OPENAI_API_KEY",
      label: "API key",
      description: "OpenAI API key",
      type: "password",
      required: false,
      auth_method: "api_key" as const,
    },
    {
      key: "OPENAI_PASSTHROUGH",
      label: "Passthrough",
      description: "Send requests straight to OpenAI",
      type: "boolean",
      required: false,
      auth_method: "api_key" as const,
    },
    {
      key: "OPENAI_IDENTITY_PROVIDER_ID",
      label: "Identity provider ID",
      description: "OpenAI identity provider ID",
      type: "text",
      required: false,
      auth_method: "workload_identity" as const,
    },
    {
      key: "OPENAI_SERVICE_ACCOUNT_ID",
      label: "Service account ID",
      description: "OpenAI service account ID",
      type: "text",
      required: false,
      auth_method: "workload_identity" as const,
    },
  ],
}

const WORKLOAD_IDENTITY_SETUP: WorkloadIdentitySetupRead = {
  issuer_url: "https://api.example.com/oauth/workload-identity",
  subject: "organization:00000000-0000-4000-8000-000000000001",
  audience: "https://api.openai.com/v1",
  jwks_keys: [{ kty: "EC", crv: "P-256", kid: "kid-1" }],
  jwks_paste_format: "document",
  registration_hint:
    "In your OpenAI organization settings, add an identity provider for this issuer.",
}
let mockWorkloadIdentitySetup = WORKLOAD_IDENTITY_SETUP

jest.mock("@/lib/hooks", () => ({
  useProviderCredentialConfig: () => ({
    providerConfig: OPENAI_PROVIDER_CONFIG,
    providerConfigLoading: false,
    providerConfigError: null,
  }),
  useProviderWorkloadIdentitySetup: () => ({
    workloadIdentitySetup: mockWorkloadIdentitySetup,
    workloadIdentitySetupLoading: false,
    workloadIdentitySetupError: null,
  }),
}))

function createApiError(detail: {
  code: string
  field: string
  message: string
}): Error & { body: { detail: typeof detail } } {
  return Object.assign(new Error(detail.message), {
    body: { detail },
  })
}

describe("AgentCredentialsForm workload identity", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockInvalidateQueries.mockResolvedValue(undefined)
    mockWorkloadIdentitySetup = WORKLOAD_IDENTITY_SETUP
  })

  it("offers the JWKS paste fallback only when the provider accepts pasted keys", () => {
    const { unmount } = render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={jest.fn()}
      />
    )
    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Workload identity" })
    )
    expect(
      screen.getByRole("button", { name: "Copy JWKS" })
    ).toBeInTheDocument()
    unmount()

    mockWorkloadIdentitySetup = {
      ...WORKLOAD_IDENTITY_SETUP,
      jwks_paste_format: null,
    }
    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={jest.fn()}
      />
    )
    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Workload identity" })
    )
    expect(screen.queryByRole("button", { name: "Copy JWKS" })).toBeNull()
  })

  it("switches to workload identity in inline layout and submits auth_method", async () => {
    mockCreateProviderCredentials.mockResolvedValue(undefined)
    const onSuccess = jest.fn()

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={onSuccess}
      />
    )

    expect(
      screen.getByPlaceholderText("Enter your api key")
    ).toBeInTheDocument()

    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Workload identity" })
    )

    expect(screen.getByText("Trust Tracecat in OpenAI")).toBeInTheDocument()
    expect(
      screen.getByText(WORKLOAD_IDENTITY_SETUP.issuer_url)
    ).toBeInTheDocument()

    fireEvent.change(
      screen.getByPlaceholderText("Enter your identity provider id"),
      { target: { value: "idp_1" } }
    )
    fireEvent.change(
      screen.getByPlaceholderText("Enter your service account id"),
      { target: { value: "sa_1" } }
    )
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(mockCreateProviderCredentials).toHaveBeenCalledWith({
        requestBody: {
          provider: "openai",
          credentials: {
            OPENAI_IDENTITY_PROVIDER_ID: "idp_1",
            OPENAI_SERVICE_ACCOUNT_ID: "sa_1",
          },
          auth_method: "workload_identity",
        },
      })
    })
    expect(mockInvalidateQueries).toHaveBeenCalledWith({
      queryKey: ["agent-provider-credential-config", "openai"],
    })
    expect(onSuccess).toHaveBeenCalledTimes(1)
  })

  it("routes provider_federation_invalid errors on hidden fields to root", async () => {
    mockUpdateProviderCredentials.mockRejectedValueOnce(
      createApiError({
        code: "provider_federation_invalid",
        field: "OPENAI_API_KEY",
        message:
          "OpenAI workload identity cannot be combined with OPENAI_API_KEY.",
      })
    )

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={true}
        onSuccess={jest.fn()}
      />
    )

    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Workload identity" })
    )
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    expect(
      await screen.findByText(
        "OpenAI workload identity cannot be combined with OPENAI_API_KEY."
      )
    ).toBeInTheDocument()
  })

  it("attaches provider_federation_invalid errors to the active field", async () => {
    mockUpdateProviderCredentials.mockRejectedValueOnce(
      createApiError({
        code: "provider_federation_invalid",
        field: "OPENAI_IDENTITY_PROVIDER_ID",
        message:
          "OpenAI workload identity requires OPENAI_IDENTITY_PROVIDER_ID.",
      })
    )

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={true}
        onSuccess={jest.fn()}
      />
    )

    fireEvent.click(
      screen.getByRole("button", { name: "Switch to Workload identity" })
    )
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    expect(
      await screen.findByText(
        "OpenAI workload identity requires OPENAI_IDENTITY_PROVIDER_ID."
      )
    ).toBeInTheDocument()
  })

  it("saves a named key through onSave, keeping blank values", async () => {
    const onSave = jest.fn().mockResolvedValue(undefined)

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={jest.fn()}
        onSave={onSave}
        valuesOptional
        initialAuthMethod="workload_identity"
      />
    )

    const inputs = screen.getAllByPlaceholderText(
      "Leave blank to keep the current value"
    )
    expect(inputs).toHaveLength(2)
    fireEvent.change(inputs[1], { target: { value: "sa_2" } })
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith({
        credentials: {
          OPENAI_IDENTITY_PROVIDER_ID: "",
          OPENAI_SERVICE_ACCOUNT_ID: "sa_2",
        },
        authMethod: "workload_identity",
      })
    })
    expect(mockCreateProviderCredentials).not.toHaveBeenCalled()
    expect(mockUpdateProviderCredentials).not.toHaveBeenCalled()
  })

  it("keeps a stored on/off value unless the admin picks one", async () => {
    const onSave = jest.fn().mockResolvedValue(undefined)

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={jest.fn()}
        onSave={onSave}
        valuesOptional
        initialAuthMethod="api_key"
      />
    )

    expect(screen.queryByRole("switch")).not.toBeInTheDocument()
    expect(
      screen.getByRole("combobox", { name: "Passthrough" })
    ).toHaveTextContent("Keep current")
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith({
        credentials: { OPENAI_API_KEY: "", OPENAI_PASSTHROUGH: "" },
        authMethod: "api_key",
      })
    })
  })

  it("leaves a removed stored field out of the saved values", async () => {
    const onSave = jest.fn().mockResolvedValue(undefined)

    render(
      <AgentCredentialsForm
        layout="inline"
        provider="openai"
        providerConfigured={false}
        onSuccess={jest.fn()}
        onSave={onSave}
        valuesOptional
        initialAuthMethod="api_key"
        removableKeys={["OPENAI_API_KEY"]}
      />
    )

    fireEvent.click(screen.getByRole("button", { name: "Remove" }))
    expect(screen.getByPlaceholderText("Removed when you save")).toBeDisabled()
    fireEvent.click(screen.getByRole("button", { name: "Save credentials" }))

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith({
        credentials: { OPENAI_PASSTHROUGH: "" },
        authMethod: "api_key",
      })
    })
  })
})
