import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  secretsCreateSecret,
  secretsDeleteSecretById,
  secretsUpdateSecretById,
  variablesCreateVariable,
  variablesDeleteVariableById,
  variablesUpdateVariableById,
} from "@/client"
import { contentPackQueryKey } from "@/hooks/use-content-pack"
import { useWorkspaceSecrets, useWorkspaceVariables } from "@/lib/hooks"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => {
  const actual = jest.requireActual("@/client")
  return {
    ...actual,
    secretsListSecrets: jest.fn().mockResolvedValue([]),
    secretsCreateSecret: jest.fn(),
    secretsUpdateSecretById: jest.fn(),
    secretsDeleteSecretById: jest.fn(),
    variablesListVariables: jest.fn().mockResolvedValue([]),
    variablesCreateVariable: jest.fn(),
    variablesUpdateVariableById: jest.fn(),
    variablesDeleteVariableById: jest.fn(),
  }
})

jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))

const WORKSPACE_ID = "workspace-1"

describe("Credentials and Variables page mutations", () => {
  let queryClient: QueryClient

  beforeEach(() => {
    queryClient = new QueryClient({
      defaultOptions: {
        mutations: { retry: false },
        queries: { retry: false },
      },
    })
    jest.clearAllMocks()
    ;(secretsCreateSecret as jest.Mock).mockResolvedValue(undefined)
    ;(secretsUpdateSecretById as jest.Mock).mockResolvedValue(undefined)
    ;(secretsDeleteSecretById as jest.Mock).mockResolvedValue(undefined)
    ;(variablesCreateVariable as jest.Mock).mockResolvedValue(undefined)
    ;(variablesUpdateVariableById as jest.Mock).mockResolvedValue(undefined)
    ;(variablesDeleteVariableById as jest.Mock).mockResolvedValue(undefined)
  })

  function wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }

  function contentPackInvalidations(spy: jest.SpyInstance): number {
    const key = JSON.stringify(contentPackQueryKey(WORKSPACE_ID))
    return spy.mock.calls.filter(
      ([filters]) => JSON.stringify(filters?.queryKey) === key
    ).length
  }

  it("refreshes Getting started status after each secret change", async () => {
    const spy = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useWorkspaceSecrets(WORKSPACE_ID, { listEnabled: false }),
      { wrapper }
    )

    await act(async () => {
      await result.current.createSecret({
        name: "crowdstrike",
        type: "custom",
        keys: [{ key: "CROWDSTRIKE_CLIENT_ID", value: "cid" }],
      })
    })
    expect(contentPackInvalidations(spy)).toBe(1)

    await act(async () => {
      await result.current.updateSecretById({ secretId: "s-1", params: {} })
    })
    expect(contentPackInvalidations(spy)).toBe(2)

    await act(async () => {
      await result.current.deleteSecretById({
        id: "s-1",
        name: "crowdstrike",
      } as Parameters<typeof result.current.deleteSecretById>[0])
    })
    expect(contentPackInvalidations(spy)).toBe(3)
  })

  it("refreshes Getting started status after each variable change", async () => {
    const spy = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = renderHook(
      () => useWorkspaceVariables(WORKSPACE_ID, { listEnabled: false }),
      { wrapper }
    )

    await act(async () => {
      await result.current.createVariable({
        name: "crowdstrike",
        values: { base_url: "https://api.crowdstrike.com" },
      })
    })
    expect(contentPackInvalidations(spy)).toBe(1)

    await act(async () => {
      await result.current.updateVariableById({
        variableId: "v-1",
        params: { values: { base_url: "https://api.eu-1.crowdstrike.com" } },
      } as Parameters<typeof result.current.updateVariableById>[0])
    })
    expect(contentPackInvalidations(spy)).toBe(2)

    await act(async () => {
      await result.current.deleteVariableById({
        id: "v-1",
        name: "crowdstrike",
      } as Parameters<typeof result.current.deleteVariableById>[0])
    })
    expect(contentPackInvalidations(spy)).toBe(3)
  })
})
