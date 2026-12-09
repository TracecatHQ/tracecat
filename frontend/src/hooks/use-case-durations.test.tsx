import { renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import type { CaseDurationRead } from "@/client"
import { useCaseDurations } from "@/hooks/use-case-durations"
import { listCaseDurations } from "@/lib/case-durations"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/lib/case-durations", () => ({
  listCaseDurations: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

const caseId = "case-test"
const workspaceId = "workspace-test"

function duration(endedAt: string | null): CaseDurationRead {
  return {
    id: "definition-1",
    case_id: caseId,
    definition_id: "definition-1",
    started_at: "2026-12-08T10:00:00Z",
    ended_at: endedAt,
    duration: endedAt ? "PT1H" : null,
  }
}

function wrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
}

describe("useCaseDurations", () => {
  beforeEach(() => {
    jest.mocked(listCaseDurations).mockReset()
  })

  it("reads again after a newer case fetch, even with a read in flight", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    // The first read is slow and returns the duration from before the case
    // was closed; the second returns it ended.
    let resolveFirst: (value: CaseDurationRead[]) => void = () => {}
    jest
      .mocked(listCaseDurations)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve
          })
      )
      .mockResolvedValueOnce([duration("2026-12-08T11:00:00Z")])

    const { result, rerender } = renderHook(
      ({ caseVersion }: { caseVersion: number }) =>
        useCaseDurations({ caseId, workspaceId, caseVersion, enabled: true }),
      { initialProps: { caseVersion: 1 }, wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(listCaseDurations).toHaveBeenCalledTimes(1))

    // The case is refetched after the close while the first read is pending.
    rerender({ caseVersion: 2 })
    resolveFirst([duration(null)])

    await waitFor(() => expect(listCaseDurations).toHaveBeenCalledTimes(2))
    await waitFor(() =>
      expect(result.current.caseDurations?.[0]?.ended_at).toBe(
        "2026-12-08T11:00:00Z"
      )
    )
  })

  it("does not carry one case's durations over to another case", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    let resolveOther: (value: CaseDurationRead[]) => void = () => {}
    jest
      .mocked(listCaseDurations)
      .mockResolvedValueOnce([duration("2026-12-08T11:00:00Z")])
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOther = resolve
          })
      )

    const { result, rerender } = renderHook(
      ({ id }: { id: string }) =>
        useCaseDurations({
          caseId: id,
          workspaceId,
          caseVersion: 1,
          enabled: true,
        }),
      { initialProps: { id: caseId }, wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.caseDurations).toHaveLength(1))

    rerender({ id: "other-case" })
    await waitFor(() => expect(listCaseDurations).toHaveBeenCalledTimes(2))
    expect(result.current.caseDurations).toBeUndefined()

    resolveOther([])
    await waitFor(() => expect(result.current.caseDurations).toEqual([]))
  })

  it("keeps the last durations when a reread fails", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    jest
      .mocked(listCaseDurations)
      .mockResolvedValueOnce([duration("2026-12-08T11:00:00Z")])
      .mockRejectedValueOnce(new Error("unavailable"))

    const { result, rerender } = renderHook(
      ({ caseVersion }: { caseVersion: number }) =>
        useCaseDurations({ caseId, workspaceId, caseVersion, enabled: true }),
      { initialProps: { caseVersion: 1 }, wrapper: wrapper(queryClient) }
    )
    await waitFor(() => expect(result.current.caseDurations).toHaveLength(1))

    rerender({ caseVersion: 2 })
    await waitFor(() => expect(result.current.caseDurationsError).toBeTruthy())

    expect(result.current.caseDurations?.[0]?.ended_at).toBe(
      "2026-12-08T11:00:00Z"
    )
  })

  it("rereads a cached case when it is shown again", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    jest
      .mocked(listCaseDurations)
      .mockResolvedValueOnce([duration(null)])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([duration("2026-12-08T11:00:00Z")])

    const { result, rerender } = renderHook(
      ({ id, caseVersion }: { id: string; caseVersion: number }) =>
        useCaseDurations({
          caseId: id,
          workspaceId,
          caseVersion,
          enabled: true,
        }),
      {
        initialProps: { id: caseId, caseVersion: 1 },
        wrapper: wrapper(queryClient),
      }
    )
    await waitFor(() => expect(result.current.caseDurations).toHaveLength(1))
    rerender({ id: "other-case", caseVersion: 2 })
    await waitFor(() => expect(result.current.caseDurations).toEqual([]))

    // Back to the first case: its fetch since then is a newer version.
    rerender({ id: caseId, caseVersion: 3 })

    await waitFor(() =>
      expect(result.current.caseDurations?.[0]?.ended_at).toBe(
        "2026-12-08T11:00:00Z"
      )
    )
    expect(listCaseDurations).toHaveBeenCalledTimes(3)
  })

  it("does not read before the case has loaded", () => {
    const queryClient = new QueryClient()
    renderHook(
      () =>
        useCaseDurations({
          caseId,
          workspaceId,
          caseVersion: 0,
          enabled: true,
        }),
      { wrapper: wrapper(queryClient) }
    )

    expect(listCaseDurations).not.toHaveBeenCalled()
  })
})
