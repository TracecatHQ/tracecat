import Cookies from "js-cookie"

/** Cookie read by the API to resolve the active organization within a session. */
export const ACTIVE_ORGANIZATION_COOKIE = "tracecat:active-org-id"

/**
 * Switch the active organization for the current session and reload `/workspaces`
 * so all org-scoped client caches and providers re-bootstrap cleanly.
 */
export function switchOrganization(organizationId: string): void {
  Cookies.set(ACTIVE_ORGANIZATION_COOKIE, organizationId, {
    sameSite: "lax",
    secure:
      typeof window !== "undefined" && window.location.protocol === "https:",
  })
  window.location.assign("/workspaces")
}
