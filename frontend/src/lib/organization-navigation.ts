import Cookies from "js-cookie"

/** Cookie read by the API to resolve the active organization within a session. */
export const ACTIVE_ORGANIZATION_COOKIE = "tracecat:active-org-id"

/**
 * Pin the active-organization cookie to the currently displayed organization
 * when no session cookie is set yet. Prevents updating `default_organization_id`
 * from silently shifting subsequent in-session API requests to another org.
 */
export function ensureActiveOrganizationCookie(organizationId: string): void {
  if (Cookies.get(ACTIVE_ORGANIZATION_COOKIE)) {
    return
  }
  Cookies.set(ACTIVE_ORGANIZATION_COOKIE, organizationId, {
    sameSite: "lax",
    secure:
      typeof window !== "undefined" && window.location.protocol === "https:",
  })
}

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
