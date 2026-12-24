import { render, screen } from "@testing-library/react"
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
  useSecretDefinitions: () => ({
    secretDefinitions: [
      {
        name: "slack",
        keys: ["SLACK_BOT_TOKEN"],
        secret_type: "custom",
        actions: [],
        action_count: 0,
      },
      {
        name: "shodan",
        keys: ["SHODAN_API_KEY"],
        secret_type: "custom",
        actions: [],
        action_count: 0,
      },
    ],
  }),
  useWorkspaceSecrets: () => ({
    secrets: [
      {
        id: "secret-1",
        name: "slack",
        type: "custom",
        source: "local",
        environment: "default",
        keys: ["SLACK_BOT_TOKEN"],
      },
      {
        id: "secret-2",
        name: "internal_api",
        type: "custom",
        source: "local",
        environment: "default",
        keys: ["TOKEN"],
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

beforeEach(() => {
  mockScopes = { "secret:create": true, "secret:update": true }
})

it("lists built-in credentials too by default", () => {
  render(<WorkspaceCredentialsInventory />)

  expect(screen.getByText("internal_api")).toBeInTheDocument()
  expect(screen.getByText("slack")).toBeInTheDocument()
  expect(screen.getByText("shodan")).toBeInTheDocument()
})

it("lists only user-created secrets with the custom scope", () => {
  render(<WorkspaceCredentialsInventory scope="custom" />)

  expect(screen.getByPlaceholderText("Search secrets...")).toBeInTheDocument()
  expect(screen.getByText("1 secret")).toBeInTheDocument()
  expect(screen.getByText("1 environment")).toBeInTheDocument()
  expect(screen.getByText("internal_api")).toBeInTheDocument()
  // Built-in credentials, connected or not, live under Integrations.
  expect(screen.queryByText("slack")).not.toBeInTheDocument()
  expect(screen.queryByText("shodan")).not.toBeInTheDocument()
})

it("limits the list to the given names", () => {
  render(<WorkspaceCredentialsInventory names={new Set(["slack"])} embedded />)

  expect(screen.getByText("slack")).toBeInTheDocument()
  expect(screen.queryByText("internal_api")).not.toBeInTheDocument()
  expect(screen.queryByText("shodan")).not.toBeInTheDocument()
})
