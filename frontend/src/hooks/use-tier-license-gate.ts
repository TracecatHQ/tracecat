import { useCallback } from "react"
import { toast } from "@/components/ui/use-toast"
import { useAppInfo } from "@/lib/hooks"

/**
 * Returns a function to call before a platform admin saves a tier or an
 * organization's tier. Without multi-tenancy it shows a toast and returns
 * `true`, and the caller must not save.
 */
export function useTierLicenseGate(): () => boolean {
  const { appInfo } = useAppInfo()
  const multiTenantOff =
    appInfo !== undefined && appInfo.ee_multi_tenant !== true
  return useCallback(() => {
    if (!multiTenantOff) {
      return false
    }
    toast({
      title: "Enterprise license required",
      description: "Your changes were not saved.",
    })
    return true
  }, [multiTenantOff])
}
