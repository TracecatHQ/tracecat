"use client"

import Cookies from "js-cookie"
import { useRouter } from "next/navigation"
import { useCallback } from "react"
import {
  type ApiError,
  type AuthAuthDatabaseLoginData,
  authAuthDatabaseLogin,
  authAuthDatabaseLogout,
  authRegisterRegister,
} from "@/client"
import { authConfig } from "@/config/auth"
import { getCurrentUser, User } from "@/lib/auth"
import { type QueryClient, useQuery, useQueryClient } from "@/lib/query"
import { getMfaStatus, isMfaPending } from "@/lib/webauthn"

/** Root query key of `useWorkspaceMcpAccess`, cleared when the account changes. */
export const MCP_ACCESS_QUERY_KEY = ["workspace-mcp-access"] as const

/** Root query key of the notification hooks, cleared when the account changes. */
export const NOTIFICATIONS_QUERY_KEY = ["notifications"] as const

/** Root query key of workspace listing hooks, cleared when the account changes. */
export const WORKSPACES_QUERY_KEY = ["workspaces"] as const

/** Root query key of `useOrganization`, cleared when the account changes. */
export const CURRENT_ORGANIZATION_QUERY_KEY = ["current-organization"] as const

/** Root query key of `useOrganizationMemberships`, cleared when the account changes. */
export const ORGANIZATION_MEMBERSHIPS_QUERY_KEY = [
  "organization-memberships",
] as const

/** Drop cached data that belongs to one account, so the next never sees it. */
function removeAccountQueries(queryClient: QueryClient) {
  // MCP access lists other users' tokens and IPs for admins, the inbox holds
  // the user's own messages, and org/workspace lists are scoped to the
  // signed-in account and active organization.
  queryClient.removeQueries({ queryKey: MCP_ACCESS_QUERY_KEY })
  queryClient.removeQueries({ queryKey: NOTIFICATIONS_QUERY_KEY })
  queryClient.removeQueries({ queryKey: WORKSPACES_QUERY_KEY })
  queryClient.removeQueries({ queryKey: CURRENT_ORGANIZATION_QUERY_KEY })
  queryClient.removeQueries({ queryKey: ORGANIZATION_MEMBERSHIPS_QUERY_KEY })
}

/* ── AUTH ACTIONS HOOK ─────────────────────────────────────────────────── */

export function useAuthActions() {
  const queryClient = useQueryClient()
  const router = useRouter()

  const login = useCallback(
    async (data: AuthAuthDatabaseLoginData) => {
      const loginResponse = await authAuthDatabaseLogin(data)
      removeAccountQueries(queryClient)
      await queryClient.invalidateQueries({
        queryKey: ["auth"],
      })
      // The new session reads as signed out until MFA is done, so send the
      // user to the challenge, keeping the sign-in query (returnUrl).
      const mfaStatus = await getMfaStatus().catch(() => null)
      if (mfaStatus && isMfaPending(mfaStatus.state)) {
        router.replace(`/mfa${window.location.search}`)
      }
      return loginResponse
    },
    [queryClient, router]
  )

  const logout = useCallback(
    async (redirectUrl?: string) => {
      const logoutResponse = await authAuthDatabaseLogout()
      Cookies.remove("tracecat:active-org-id")
      // Clear the legacy literal name as well as js-cookie's encoded name.
      document.cookie =
        "tracecat:active-org-id=; Path=/; Max-Age=0; SameSite=Lax"
      // Mark the user signed out before dropping cached queries so mounted
      // auth-gated hooks do not immediately refetch while unauthenticated.
      queryClient.setQueryData(["auth"], null)
      removeAccountQueries(queryClient)
      await queryClient.invalidateQueries({
        queryKey: ["auth"],
      })
      router.push(redirectUrl ?? "/sign-in")
      return logoutResponse
    },
    [queryClient, router]
  )

  return {
    login,
    logout,
    register: authRegisterRegister,
  }
}

/* ── MAIN AUTH HOOK (REPLACES CONTEXT) ─────────────────────────────────── */

export function useAuth() {
  const {
    data: user,
    isLoading: userIsLoading,
    error: userError,
  } = useQuery<User | null, ApiError>({
    queryKey: ["auth"],
    queryFn: async () => {
      const userRead = await getCurrentUser()
      return userRead ? new User(userRead) : null
    },
    retry: false,
    staleTime: authConfig.staleTime,
    refetchOnWindowFocus: true,
  })

  return { user: user ?? null, userIsLoading, userError }
}
