import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  connectionDisconnectRequirements,
  useSaveConnection,
} from "@/hooks/use-content-pack"
import { QueryClient, QueryClientProvider } from "@/lib/query"

const mockSecretsListSecrets = jest.fn()
const mockSecretsUpdateSecretById = jest.fn()
const mockSecretsCreateSecret = jest.fn()
const mockVariablesGetVariableByName = jest.fn()
const mockVariablesUpdateVariableById = jest.fn()
const mockVariablesCreateVariable = jest.fn()

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({
    appInfo: { ee_multi_tenant: true },
    appInfoIsLoading: false,
  }),
}))

jest.mock("@/client", () => ({
  ApiError: class ApiError extends Error {
    status: number
    constructor(status: number, message = "API error") {
      super(message)
      this.status = status
    }
  },
  contentPackGetContentPack: jest.fn(),
  contentPackInstallContentPack: jest.fn(),
  secretsListSecrets: (...args: unknown[]) => mockSecretsListSecrets(...args),
  secretsUpdateSecretById: (...args: unknown[]) =>
    mockSecretsUpdateSecretById(...args),
  secretsCreateSecret: (...args: unknown[]) => mockSecretsCreateSecret(...args),
  variablesGetVariableByName: (...args: unknown[]) =>
    mockVariablesGetVariableByName(...args),
  variablesUpdateVariableById: (...args: unknown[]) =>
    mockVariablesUpdateVariableById(...args),
  variablesCreateVariable: (...args: unknown[]) =>
    mockVariablesCreateVariable(...args),
}))

describe("connectionDisconnectRequirements", () => {
  it("requires deleting named secrets on incomplete connections even without key details", () => {
    const connection = {
      id: "vendor",
      name: "Vendor",
      category: "edr",
      namespace: "tools.vendor",
      status: "incomplete" as const,
      auth: [
        {
          id: "api",
          name: "API",
          kind: "secret" as const,
          secret: "vendor",
          keys: [],
          satisfied: false,
          missing_keys: [],
        },
      ],
    }

    expect(connectionDisconnectRequirements(connection)).toEqual({
      secretNames: ["vendor"],
      oauthProviderIds: [],
      requiredScopes: ["secret:read", "secret:delete"],
    })
  })

  it("does not require secret deletion for not-connected connections", () => {
    const connection = {
      id: "vendor",
      name: "Vendor",
      category: "edr",
      namespace: "tools.vendor",
      status: "not_connected" as const,
      auth: [
        {
          id: "api",
          name: "API",
          kind: "secret" as const,
          secret: "vendor",
          keys: [],
          satisfied: false,
        },
      ],
    }

    expect(connectionDisconnectRequirements(connection)).toEqual({
      secretNames: [],
      oauthProviderIds: [],
      requiredScopes: [],
    })
  })
})

describe("useSaveConnection", () => {
  beforeEach(() => {
    mockSecretsListSecrets.mockReset()
    mockSecretsUpdateSecretById.mockReset().mockResolvedValue({})
    mockSecretsCreateSecret.mockReset().mockResolvedValue({})
    mockVariablesGetVariableByName.mockReset()
    mockVariablesUpdateVariableById.mockReset().mockResolvedValue({})
    mockVariablesCreateVariable.mockReset().mockResolvedValue({})
  })

  it("updates the default-environment secret when the same secret name exists in multiple environments", async () => {
    mockSecretsListSecrets.mockResolvedValue([
      {
        id: "sec-prod",
        name: "okta",
        environment: "production",
        keys: ["OKTA_API_TOKEN"],
      },
      {
        id: "sec-default",
        name: "okta",
        environment: "default",
        keys: ["OKTA_API_TOKEN"],
      },
    ])
    mockVariablesGetVariableByName.mockResolvedValue({
      id: "var-default",
      values: { base_url: "https://old.okta.com" },
    })

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )

    const { result } = renderHook(() => useSaveConnection("ws-1"), { wrapper })

    await act(async () => {
      await result.current.saveConnection({
        connection: {
          id: "okta",
          name: "Okta",
          category: "identity",
          namespace: "tools.okta",
          status: "connected",
          auth: [],
          settings_variable: "okta",
          settings: [],
        },
        auth: {
          id: "okta_api_token",
          name: "API token",
          kind: "secret",
          secret: "okta",
          keys: ["OKTA_API_TOKEN"],
          satisfied: true,
          missing_keys: [],
        },
        secretValues: { OKTA_API_TOKEN: "new-token" },
        settingValues: { base_url: "https://new.okta.com" },
      })
    })

    expect(mockSecretsListSecrets).toHaveBeenCalledWith({ workspaceId: "ws-1" })
    expect(mockSecretsUpdateSecretById).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      secretId: "sec-default",
      requestBody: { keys: [{ key: "OKTA_API_TOKEN", value: "new-token" }] },
    })
    expect(mockSecretsCreateSecret).not.toHaveBeenCalled()
    expect(mockVariablesGetVariableByName).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      variableName: "okta",
      environment: "default",
    })
    expect(mockVariablesUpdateVariableById).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      variableId: "var-default",
      requestBody: { values: { base_url: "https://new.okta.com" } },
    })
  })

  it("preserves all existing keys including extra keys outside the connection manifest when updating a secret", async () => {
    mockSecretsListSecrets.mockResolvedValue([
      {
        id: "sec-jira",
        name: "jira",
        environment: "default",
        keys: ["JIRA_USEREMAIL", "JIRA_API_TOKEN", "CUSTOM_WORKFLOW_TOKEN"],
      },
    ])

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )

    const { result } = renderHook(() => useSaveConnection("ws-1"), { wrapper })

    await act(async () => {
      await result.current.saveConnection({
        connection: {
          id: "jira",
          name: "Jira",
          category: "ticketing",
          namespace: "tools.jira",
          status: "connected",
          auth: [],
          settings_variable: "jira",
          settings: [],
        },
        auth: {
          id: "api_token",
          name: "API token",
          kind: "secret",
          secret: "jira",
          keys: ["JIRA_USEREMAIL", "JIRA_API_TOKEN"],
          satisfied: true,
          missing_keys: [],
        },
        secretValues: { JIRA_USEREMAIL: "", JIRA_API_TOKEN: "rotated-token" },
        settingValues: {},
      })
    })

    expect(mockSecretsUpdateSecretById).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      secretId: "sec-jira",
      requestBody: {
        keys: [
          { key: "JIRA_USEREMAIL", value: "" },
          { key: "JIRA_API_TOKEN", value: "rotated-token" },
          { key: "CUSTOM_WORKFLOW_TOKEN", value: "" },
        ],
      },
    })
  })
})
