import { useFeatureFlag } from "@/hooks/use-feature-flags"
import { useAppInfo } from "@/lib/hooks"

/**
 * Whether the built-in content pack and Getting started are on: single-tenant
 * deployments with the `builtin-content-pack` feature flag. False while app
 * info or feature flags are loading, so nothing flashes in and out.
 */
export function useBuiltinContentPackEnabled(): boolean {
  const { appInfo, appInfoIsLoading } = useAppInfo()
  const { isFeatureEnabled } = useFeatureFlag()
  return (
    !appInfoIsLoading &&
    appInfo?.ee_multi_tenant === false &&
    isFeatureEnabled("builtin-content-pack")
  )
}
