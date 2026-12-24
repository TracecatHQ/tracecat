import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { PropsWithChildren } from "react"
import type { ConnectionRead, ContentPackRead } from "@/client"
import { WorkspaceCredentialsInventory } from "@/components/workspaces/workspace-credentials-inventory"

const mockOpenSetup = jest.fn()
let mockConnections: ConnectionRead[] = []
let mockScopes: Record<string, boolean> = {}
let mockBuiltinFlagOn = true
let mockMultiTenant = false

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) =>
      mockBuiltinFlagOn && flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({ isManaged: () => false }),
}))
jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: () => ({
    contentPack: { connections: mockConnections } as unknown as ContentPackRead,
  }),
}))
jest.mock("@/components/onboarding/setup-tracecat-dialog", () => ({
  useSetupTracecat: () => ({ open: mockOpenSetup }),
}))
jest.mock("@/components/managed/managed-resource-status", () => ({
  ManagedResourceStatus: () => null,
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "example-workspace",
}))
jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({ appInfo: { ee_multi_tenant: mockMultiTenant } }),
  useSecretDefinitions: () => ({ secretDefinitions: [] }),
  useWorkspaceSecrets: () => ({
    secrets: [
      {
        id: "secret-1",
        name: "crowdstrike",
        type: "custom",
        source: "local",
        environment: "default",
        keys: ["CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"],
      },
    ],
  }),
}))
jest.mock("@/components/catalog/catalog-header", () => ({
  CatalogHeader: () => null,
}))
jest.mock("@/components/icons", () => ({
  AwsIcon: () => null,
  SecretIcon: () => null,
}))
jest.mock("@/components/workspaces/create-credential-dialog", () => ({
  CreateCredentialDialog: () => null,
}))
jest.mock("@/components/workspaces/edit-workspace-secret", () => ({
  EditCredentialsDialog: ({ children }: PropsWithChildren) => children,
  EditCredentialsDialogTrigger: ({ children }: PropsWithChildren) => children,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: () => false }),
}))
jest.mock("@/hooks/use-agent-channel-bots", () => ({
  useSlackUdfChannelBotAuth: () => ({ data: undefined }),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockScopes[scope] ?? false,
}))
jest.mock("@/components/workspaces/delete-workspace-secret", () => ({
  DeleteSecretAlertDialog: ({ children }: PropsWithChildren) => children,
  DeleteSecretAlertDialogTrigger: ({ children }: PropsWithChildren) => children,
}))

function crowdstrike(status: ConnectionRead["status"]): ConnectionRead {
  return {
    id: "crowdstrike",
    name: "CrowdStrike Falcon",
    category: "edr",
    namespace: "tools.crowdstrike",
    status,
    auth: [
      {
        id: "api_client",
        name: "API client",
        kind: "secret",
        secret: "crowdstrike",
        satisfied: true,
        missing_keys: [],
      },
    ],
    settings: [
      {
        key: "base_url",
        name: "API base URL",
        required: true,
        is_set: status === "connected",
      },
    ],
  }
}

beforeEach(() => {
  mockOpenSetup.mockReset()
  mockBuiltinFlagOn = true
  mockMultiTenant = false
  mockScopes = {
    "secret:create": true,
    "secret:update": true,
    "variable:create": true,
    "variable:update": true,
  }
})

it("shows what Getting started still needs instead of Connected", async () => {
  mockConnections = [crowdstrike("incomplete")]
  render(<WorkspaceCredentialsInventory />)

  expect(screen.getByText("Needs URL")).toBeInTheDocument()
  expect(screen.queryByText("Connected")).not.toBeInTheDocument()

  await userEvent.setup().click(
    screen.getByRole("button", {
      name: "Finish CrowdStrike Falcon setup in Getting started",
    })
  )
  expect(mockOpenSetup).toHaveBeenCalledWith("tools", "crowdstrike")
})

it("keeps Connected when the built-in connection is complete", () => {
  mockConnections = [crowdstrike("connected")]
  render(<WorkspaceCredentialsInventory />)

  expect(screen.getByText("Connected")).toBeInTheDocument()
  expect(screen.queryByText("Needs URL")).not.toBeInTheDocument()
  expect(
    screen.queryByRole("button", { name: /Finish .* setup/ })
  ).not.toBeInTheDocument()
})

it.each([
  "secret:create",
  "secret:update",
  "variable:create",
  "variable:update",
])("hides Finish setup without %s", (missingScope) => {
  mockScopes[missingScope] = false
  mockConnections = [crowdstrike("incomplete")]
  render(<WorkspaceCredentialsInventory />)

  expect(
    screen.queryByRole("button", {
      name: "Finish CrowdStrike Falcon setup in Getting started",
    })
  ).not.toBeInTheDocument()
})

it.each([
  { label: "multi-tenant", multiTenant: true, flagEnabled: true },
  { label: "feature flag off", multiTenant: false, flagEnabled: false },
])(
  "hides Finish setup on $label deployments",
  ({ multiTenant, flagEnabled }) => {
    mockConnections = [crowdstrike("incomplete")]
    mockMultiTenant = multiTenant
    mockBuiltinFlagOn = flagEnabled

    render(<WorkspaceCredentialsInventory />)

    expect(
      screen.queryByRole("button", {
        name: "Finish CrowdStrike Falcon setup in Getting started",
      })
    ).not.toBeInTheDocument()
  }
)
