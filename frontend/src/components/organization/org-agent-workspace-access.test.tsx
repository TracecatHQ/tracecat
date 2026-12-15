import { render, screen } from "@testing-library/react"
import { OrgAgentWorkspaceAccess } from "@/components/organization/org-agent-workspace-access"

let mockAgentAddons = true

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) => key === "agent_addons" && mockAgentAddons,
    isLoading: false,
    hasEntitlementData: true,
  }),
}))

jest.mock("@/components/organization/org-agent-provider-keys-panel", () => ({
  useProviderKeyData: () => ({
    keys: [],
    bindings: [],
    keysById: new Map(),
    workspaces: [{ id: "ws-1", name: "SecOps" }],
    names: { workspaces: new Map(), presets: new Map() },
    loading: false,
    error: null,
  }),
}))

jest.mock("@/hooks/use-agent-provider-keys", () => ({
  PROVIDER_KEY_QUERY_KEYS: { fallback: ["fallback"] },
  workspaceModelAccessQueryKey: (id: string) => ["access", id],
  useWorkspaceModelAccess: () => ({
    modelAccess: { inherit_all: true, catalog_ids: [], candidates: [] },
    modelAccessLoading: false,
    modelAccessError: null,
  }),
  useAgentProviderKeyWorkspaceFallback: () => ({
    fallback: { allow_default_provider_credentials: true },
    fallbackLoading: false,
    fallbackError: null,
  }),
}))

jest.mock("@/lib/hooks", () => ({
  useModelProvidersStatus: () => ({ providersStatus: {} }),
  useProviderCredentialConfigs: () => ({ providerConfigs: [] }),
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}))

describe("OrgAgentWorkspaceAccess", () => {
  it("offers model editing only with the agent add-ons entitlement", () => {
    mockAgentAddons = true
    const { unmount } = render(<OrgAgentWorkspaceAccess />)
    expect(
      screen.getByRole("button", { name: "Edit models" })
    ).toBeInTheDocument()
    unmount()

    mockAgentAddons = false
    render(<OrgAgentWorkspaceAccess />)
    expect(screen.getByText("SecOps", { selector: "h3" })).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Edit models" })
    ).not.toBeInTheDocument()
  })
})
