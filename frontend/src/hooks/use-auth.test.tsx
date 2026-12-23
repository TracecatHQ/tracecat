import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  CURRENT_ORGANIZATION_QUERY_KEY,
  MCP_ACCESS_QUERY_KEY,
  NOTIFICATIONS_QUERY_KEY,
  ORGANIZATION_MEMBERSHIPS_QUERY_KEY,
  useAuth,
  useAuthActions,
  WORKSPACES_QUERY_KEY,
} from "@/hooks/use-auth"
import { QueryClient, QueryClientProvider, useQuery } from "@/lib/query"

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
}))

jest.mock("@/client", () => ({
  authAuthDatabaseLogin: jest.fn(async () => ({})),
  authAuthDatabaseLogout: jest.fn(async () => ({})),
  authRegisterRegister: jest.fn(),
}))

jest.mock("@/lib/webauthn", () => ({
  getMfaStatus: jest.fn(async () => null),
  isMfaPending: jest.fn(() => false),
}))

function setup() {
  const queryClient = new QueryClient()
  queryClient.setQueryData([...NOTIFICATIONS_QUERY_KEY, "list", "all", null], {
    pages: [{ items: [{ title: "Previous account's message" }] }],
  })
  queryClient.setQueryData([...NOTIFICATIONS_QUERY_KEY, "unread-count"], {
    count: 3,
  })
  queryClient.setQueryData([...MCP_ACCESS_QUERY_KEY, "ws-1"], [])
  queryClient.setQueryData(
    [...WORKSPACES_QUERY_KEY],
    [{ id: "ws-1", name: "Previous account workspace" }]
  )
  queryClient.setQueryData([...CURRENT_ORGANIZATION_QUERY_KEY], {
    id: "org-1",
    name: "Previous account org",
  })
  queryClient.setQueryData(
    [...ORGANIZATION_MEMBERSHIPS_QUERY_KEY],
    [{ id: "org-1", name: "Previous account org" }]
  )
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
  const { result } = renderHook(() => useAuthActions(), { wrapper })
  return { queryClient, result }
}

function remainingAccountQueries(queryClient: QueryClient) {
  return [
    ...queryClient
      .getQueryCache()
      .findAll({ queryKey: NOTIFICATIONS_QUERY_KEY }),
    ...queryClient.getQueryCache().findAll({ queryKey: MCP_ACCESS_QUERY_KEY }),
    ...queryClient.getQueryCache().findAll({ queryKey: WORKSPACES_QUERY_KEY }),
    ...queryClient
      .getQueryCache()
      .findAll({ queryKey: CURRENT_ORGANIZATION_QUERY_KEY }),
    ...queryClient
      .getQueryCache()
      .findAll({ queryKey: ORGANIZATION_MEMBERSHIPS_QUERY_KEY }),
  ]
}

describe("useAuthActions", () => {
  it("drops the previous account's cached queries on sign out", async () => {
    const { queryClient, result } = setup()
    await act(async () => {
      await result.current.logout()
    })
    expect(remainingAccountQueries(queryClient)).toHaveLength(0)
  })

  it("drops the previous account's cached queries on sign in", async () => {
    const { queryClient, result } = setup()
    await act(async () => {
      await result.current.login({
        formData: { username: "user@example.com", password: "synthetic" },
      })
    })
    expect(remainingAccountQueries(queryClient)).toHaveLength(0)
  })

  it("does not refetch mounted auth-gated workspace queries on sign out", async () => {
    const queryClient = new QueryClient()
    queryClient.setQueryData(["auth"], { id: "user-1", email: "a@example.com" })
    queryClient.setQueryData(
      [...WORKSPACES_QUERY_KEY],
      [{ id: "ws-1", name: "Org A Workspace" }]
    )
    const fetchWorkspaces = jest.fn(async () => [])
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
    const { result } = renderHook(
      () => {
        const { user } = useAuth()
        useQuery({
          queryKey: [...WORKSPACES_QUERY_KEY],
          queryFn: fetchWorkspaces,
          enabled: Boolean(user),
          staleTime: 5 * 60 * 1000,
        })
        return useAuthActions()
      },
      { wrapper }
    )

    await act(async () => {
      await result.current.logout()
    })

    expect(fetchWorkspaces).not.toHaveBeenCalled()
    expect(queryClient.getQueryData(WORKSPACES_QUERY_KEY)).toBeUndefined()
  })
})
