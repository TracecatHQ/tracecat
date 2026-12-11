import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  MCP_ACCESS_QUERY_KEY,
  NOTIFICATIONS_QUERY_KEY,
  useAuthActions,
} from "@/hooks/use-auth"
import { QueryClient, QueryClientProvider } from "@/lib/query"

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
  ]
}

describe("useAuthActions", () => {
  it("drops the previous account's inbox on sign out", async () => {
    const { queryClient, result } = setup()
    await act(async () => {
      await result.current.logout()
    })
    expect(remainingAccountQueries(queryClient)).toHaveLength(0)
  })

  it("drops the previous account's inbox on sign in", async () => {
    const { queryClient, result } = setup()
    await act(async () => {
      await result.current.login({
        formData: { username: "user@example.com", password: "synthetic" },
      })
    })
    expect(remainingAccountQueries(queryClient)).toHaveLength(0)
  })
})
