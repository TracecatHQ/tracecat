import { renderHook } from "@testing-library/react"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"

let mockAppInfo: { ee_multi_tenant: boolean } | undefined
let mockAppInfoIsLoading = false
let mockFlags: string[] = []

jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({
    appInfo: mockAppInfo,
    appInfoIsLoading: mockAppInfoIsLoading,
  }),
}))

jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) => mockFlags.includes(flag),
    isLoading: false,
    hasFeatureData: true,
  }),
}))

describe("useBuiltinContentPackEnabled", () => {
  beforeEach(() => {
    mockAppInfo = { ee_multi_tenant: false }
    mockAppInfoIsLoading = false
    mockFlags = ["builtin-content-pack"]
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

  it("is off while app info is loading", () => {
    mockAppInfo = undefined
    mockAppInfoIsLoading = true
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(false)
  })
})
