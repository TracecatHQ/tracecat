import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import { casesUpdateCase } from "@/client"
import { useUpdateCase } from "@/lib/hooks"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  casesUpdateCase: jest.fn(),
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

function render(queryClient: QueryClient) {
  return renderHook(
    () => useUpdateCase({ workspaceId: "workspace-test", caseId: "parent" }),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    }
  )
}

function invalidatedKeys(spy: jest.SpyInstance): unknown[] {
  return spy.mock.calls.map(([filters]) => filters?.queryKey)
}

describe("useUpdateCase", () => {
  beforeEach(() => {
    jest
      .mocked(casesUpdateCase)
      .mockReset()
      .mockResolvedValue(undefined as never)
  })

  it("refetches every open case when closing one, for its sub-cases", async () => {
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = render(queryClient)

    await act(async () => {
      await result.current.updateCase({ status: "closed" })
    })

    // ["case"] matches an open sub-case's ["case", id] query.
    expect(invalidatedKeys(invalidate)).toContainEqual(["case"])
  })

  it("refetches only this case for other changes", async () => {
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = render(queryClient)

    await act(async () => {
      await result.current.updateCase({ priority: "high" })
    })

    expect(invalidatedKeys(invalidate)).toContainEqual(["case", "parent"])
    expect(invalidatedKeys(invalidate)).not.toContainEqual(["case"])
  })
})
