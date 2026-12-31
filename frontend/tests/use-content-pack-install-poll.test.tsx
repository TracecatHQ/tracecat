import { act, renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  type ContentPackRead,
  contentPackGetContentPack,
  contentPackInstallContentPack,
} from "@/client"
import { useContentPack, useInstallContentPack } from "@/hooks/use-content-pack"
import { responseActionsQueryKey } from "@/hooks/use-response-actions"
import { QueryClient, QueryClientProvider } from "@/lib/query"

const mockUseAppInfo = jest.fn()

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => mockUseAppInfo(),
}))

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  contentPackGetContentPack: jest.fn(),
  contentPackInstallContentPack: jest.fn(),
}))

const mockGet = contentPackGetContentPack as jest.Mock
const mockInstall = contentPackInstallContentPack as jest.Mock

function pack(installed: boolean, hasManagedTarget = false): ContentPackRead {
  return {
    install: { installed, has_managed_target: hasManagedTarget },
  } as unknown as ContentPackRead
}

function renderContentPack() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  function wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
  return renderHook(() => useContentPack("workspace-1"), { wrapper })
}

async function advance(ms: number) {
  await act(async () => {
    await jest.advanceTimersByTimeAsync(ms)
  })
}

describe("useContentPack install polling", () => {
  beforeEach(() => {
    jest.useFakeTimers()
    mockGet.mockReset()
    mockInstall.mockReset()
    mockUseAppInfo.mockReturnValue({
      appInfo: { ee_multi_tenant: false },
      appInfoIsLoading: false,
    })
  })

  afterEach(() => {
    jest.useRealTimers()
  })

  it("refetches until the startup apply reports installed, then stops", async () => {
    mockGet
      .mockResolvedValueOnce(pack(false))
      .mockResolvedValueOnce(pack(false))
      .mockResolvedValue(pack(true))

    const { result } = renderContentPack()
    await waitFor(() => expect(result.current.contentPack).toBeDefined())
    expect(mockGet).toHaveBeenCalledTimes(1)

    await advance(2_000)
    await advance(2_000)
    await waitFor(() =>
      expect(result.current.contentPack?.install.installed).toBe(true)
    )
    expect(mockGet).toHaveBeenCalledTimes(3)

    await advance(10_000)
    expect(mockGet).toHaveBeenCalledTimes(3)
  })

  it("stops polling after about a minute when nothing installs", async () => {
    mockGet.mockResolvedValue(pack(false))

    const { result } = renderContentPack()
    await waitFor(() => expect(result.current.contentPack).toBeDefined())

    await advance(120_000)
    expect(mockGet).toHaveBeenCalledTimes(30)
  })

  it("does not poll a workspace owned by managed rollouts", async () => {
    mockGet.mockResolvedValue(pack(false, true))

    const { result } = renderContentPack()
    await waitFor(() => expect(result.current.contentPack).toBeDefined())

    await advance(10_000)
    expect(mockGet).toHaveBeenCalledTimes(1)
  })

  it("does not poll an uninstalled workspace on multi-tenant deployments", async () => {
    mockUseAppInfo.mockReturnValue({
      appInfo: { ee_multi_tenant: true },
      appInfoIsLoading: false,
    })
    mockGet.mockResolvedValue(pack(false))

    const { result } = renderContentPack()
    await waitFor(() => expect(result.current.contentPack).toBeDefined())

    await advance(120_000)
    expect(mockGet).toHaveBeenCalledTimes(1)
  })

  it("invalidates response actions after installing the content pack", async () => {
    mockInstall.mockResolvedValue(pack(true))
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const invalidateSpy = jest.spyOn(queryClient, "invalidateQueries")
    function wrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      )
    }

    const { result } = renderHook(() => useInstallContentPack("workspace-1"), {
      wrapper,
    })
    await act(async () => {
      await result.current.installContentPack()
    })

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: responseActionsQueryKey("workspace-1"),
    })
  })
})
