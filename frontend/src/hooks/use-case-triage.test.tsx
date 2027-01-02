import { renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { type CaseTriageRead, caseTriageGetCaseTriage } from "@/client"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  caseTriageGetCaseTriage: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

const caseId = "case-test"
const workspaceId = "workspace-test"

function triage(status: CaseTriageRead["status"]): CaseTriageRead {
  return { status } as CaseTriageRead
}

function wrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
}

function newQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } })
}

describe("useCaseTriage", () => {
  beforeEach(() => {
    jest.mocked(caseTriageGetCaseTriage).mockReset()
  })

  it("refreshes the case when an active run finishes", async () => {
    const queryClient = newQueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    jest
      .mocked(caseTriageGetCaseTriage)
      .mockResolvedValueOnce(triage("running"))
      .mockResolvedValueOnce(triage("completed"))

    const { result } = renderHook(
      () => useCaseTriage({ workspaceId, caseId }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() =>
      expect(result.current.caseTriage?.status).toBe("running")
    )
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["case", caseId] })

    await queryClient.refetchQueries({
      queryKey: ["case-triage", workspaceId, caseId],
    })
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["case", caseId] })
    )
  })

  it("does not refresh the case for a run that was already finished", async () => {
    const queryClient = newQueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    jest.mocked(caseTriageGetCaseTriage).mockResolvedValue(triage("completed"))

    const { result } = renderHook(
      () => useCaseTriage({ workspaceId, caseId }),
      { wrapper: wrapper(queryClient) }
    )
    await waitFor(() =>
      expect(result.current.caseTriage?.status).toBe("completed")
    )
    expect(invalidate).not.toHaveBeenCalled()
  })
})
