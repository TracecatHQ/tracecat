import { renderHook } from "@testing-library/react"
import {
  useBuiltinContentPackEnabled,
  useBuiltinContentPackStatus,
} from "@/hooks/use-builtin-content-pack-enabled"

describe("useBuiltinContentPackEnabled", () => {
  it("is always enabled", () => {
    const { result } = renderHook(() => useBuiltinContentPackEnabled())
    expect(result.current).toBe(true)
  })

  it("returns an enabled, settled status", () => {
    const { result } = renderHook(() => useBuiltinContentPackStatus())
    expect(result.current).toEqual({ enabled: true, isLoading: false })
  })
})
