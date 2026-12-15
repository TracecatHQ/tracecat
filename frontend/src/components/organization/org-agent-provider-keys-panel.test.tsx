import { render, screen } from "@testing-library/react"
import type { AgentProviderKeyRead } from "@/client"
import {
  AllKeysView,
  type ProviderKeyData,
  ProviderKeysSection,
} from "@/components/organization/org-agent-provider-keys-panel"

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}))

const KEY: AgentProviderKeyRead = {
  id: "key-1",
  provider: "openai",
  name: "SOC key",
  auth_method: "api_key",
  credential_keys: ["OPENAI_API_KEY"],
  is_corrupted: false,
  created_at: "",
  updated_at: "",
}

// Keys loaded, assignments still loading.
const PENDING: ProviderKeyData = {
  keys: [KEY],
  bindings: [],
  keysById: new Map([[KEY.id, KEY]]),
  workspaces: [],
  names: { workspaces: new Map(), presets: new Map() },
  loading: true,
  error: null,
}

describe("provider key panels", () => {
  it("wait for assignments before listing keys as unassigned", () => {
    const { unmount } = render(
      <ProviderKeysSection
        provider="openai"
        providerLabel="OpenAI"
        orgCredentialsConfigured
        onEditOrgCredentials={jest.fn()}
        data={PENDING}
      />
    )
    expect(screen.queryByText("SOC key")).not.toBeInTheDocument()
    expect(screen.queryByText("Unset")).not.toBeInTheDocument()
    unmount()

    render(
      <AllKeysView
        data={PENDING}
        providerLabel={(provider) => provider}
        onOpenProvider={jest.fn()}
      />
    )
    expect(screen.queryByText("SOC key")).not.toBeInTheDocument()
    expect(screen.queryByText("Unset")).not.toBeInTheDocument()
  })

  it("lists the key once assignments have loaded", () => {
    render(
      <ProviderKeysSection
        provider="openai"
        providerLabel="OpenAI"
        orgCredentialsConfigured
        onEditOrgCredentials={jest.fn()}
        data={{ ...PENDING, loading: false }}
      />
    )
    expect(screen.getByText("SOC key")).toBeInTheDocument()
    expect(screen.getByText("Unset")).toBeInTheDocument()
  })
})
