import { renderHook } from "@testing-library/react"
import {
  useBuiltinContentPackEnabled,
  useBuiltinContentPackStatus,
} from "@/hooks/use-builtin-content-pack-enabled"

let mockAppInfo: { ee_multi_tenant: boolean } | undefined
let mockAppInfoIsLoading = false
let mockFlags: string[] = []
let mockFlagsLoading = false

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({
    appInfo: mockAppInfo,
    appInfoIsLoading: mockAppInfoIsLoading,
  }),
}))

jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    // Like the real hook: false until the flags have loaded.
    isFeatureEnabled: (flag: string) =>
      !mockFlagsLoading && mockFlags.includes(flag),
    isLoading: mockFlagsLoading,
    hasFeatureData: !mockFlagsLoading,
  }),
}))

describe("useBuiltinContentPackEnabled", () => {
  beforeEach(() => {
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false
    mockFlags = ["builtin-content-pack"]
    mockFlagsLoading = false
  })

  it("is on for single-tenant deployments with the flag", () => {
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(true)
  })

  it("is off without the flag", () => {
    mockFlags = []
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(false)
  })

  it("is off on multi-tenant deployments even with the flag", () => {
    mockAppInfo = { ee_multi_tenant: true }
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(false)
  })

  it("reports loading until app info and flags arrive", () => {
    mockFlagsLoading = true
    const { result } = renderHook(() => useBuiltinContentPackStatus())
    expect(result.current).toEqual({ enabled: false, isLoading: true })
  })

  it("is off while app info is loading", () => {
    mockAppInfo = undefined
    mockAppInfoIsLoading = true
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(false)
  })
})
