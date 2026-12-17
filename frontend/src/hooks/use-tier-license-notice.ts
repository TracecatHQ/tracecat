import { useCallback } from "react"
import { toast } from "@/components/ui/use-toast"
import { useAppInfo } from "@/lib/hooks"

/**
 * Returns a function to call when a platform admin changes a tier or an
 * organization's tier. It shows a toast when multi-tenancy is not enabled.
 */
export function useTierLicenseNotice(): () => void {
  const { appInfo } = useAppInfo()
  const multiTenantOff =
    appInfo !== undefined && appInfo.ee_multi_tenant !== true
  return useCallback(() => {
    if (multiTenantOff) {
      toast({
        title: "Enterprise license required",
        description: "Tier changes will need an Enterprise license.",
      })
    }
  }, [multiTenantOff])
}
