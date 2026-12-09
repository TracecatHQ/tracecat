import { useFeatureFlag } from "@/hooks/use-feature-flags"
import { useAppInfo } from "@/lib/hooks"

/**
 * Whether the built-in content pack and Getting started are on, plus whether
 * that is still being decided. On means a single-tenant deployment with the
 * `builtin-content-pack` feature flag.
 */
export function useBuiltinContentPackStatus(): {
  enabled: boolean
  isLoading: boolean
} {
  const { appInfo, appInfoIsLoading } = useAppInfo()
  const { isFeatureEnabled, isLoading: flagsLoading } = useFeatureFlag()
  return {
    enabled:
      !appInfoIsLoading &&
      appInfo?.ee_multi_tenant === false &&
      isFeatureEnabled("builtin-content-pack"),
    isLoading: appInfoIsLoading || flagsLoading,
  }
}

/**
 * Whether the built-in content pack and Getting started are on: single-tenant
 * deployments with the `builtin-content-pack` feature flag. False while app
 * info or feature flags are loading, so nothing flashes in and out.
 */
export function useBuiltinContentPackEnabled(): boolean {
  return useBuiltinContentPackStatus().enabled
}
