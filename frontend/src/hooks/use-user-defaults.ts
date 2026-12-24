"use client"

import { useCallback } from "react"
import { usersUsersPatchCurrentUser } from "@/client"
import { toast } from "@/components/ui/use-toast"
import { useAuth } from "@/hooks/use-auth"
import { User } from "@/lib/auth"
import { ensureActiveOrganizationCookie } from "@/lib/organization-navigation"
import { useMutation, useQueryClient } from "@/lib/query"
import {
  buildDefaultOrganizationPatch,
  buildDefaultWorkspacePatch,
  getDefaultOrganizationId,
  getDefaultWorkspaceId,
} from "@/lib/user-settings"

/**
 * Read and update the signed-in user's pinned default organization and
 * per-organization default workspaces, persisted in `user.settings`.
 */
export function useUserDefaults() {
  const { user } = useAuth()
  const queryClient = useQueryClient()

  const { mutateAsync, isPending: isUpdating } = useMutation({
    mutationFn: (settings: Record<string, unknown>) =>
      usersUsersPatchCurrentUser({
        requestBody: { settings },
      }),
    onSuccess: (updatedUser) => {
      queryClient.setQueryData(["auth"], new User(updatedUser))
    },
    onError: () => {
      toast({
        variant: "destructive",
        title: "Failed to save default",
        description: "Could not update your default preference.",
      })
    },
  })

  const defaultOrganizationId = getDefaultOrganizationId(user?.settings)

  const getPinnedWorkspaceId = useCallback(
    (organizationId: string | undefined) =>
      getDefaultWorkspaceId(user?.settings, organizationId),
    [user?.settings]
  )

  const setDefaultOrganization = useCallback(
    async (organizationId: string | null, activeOrganizationId?: string) => {
      if (activeOrganizationId) {
        ensureActiveOrganizationCookie(activeOrganizationId)
      }
      await mutateAsync(buildDefaultOrganizationPatch(organizationId))
    },
    [mutateAsync]
  )

  const setDefaultWorkspace = useCallback(
    async (organizationId: string, workspaceId: string | null) => {
      await mutateAsync(buildDefaultWorkspacePatch(organizationId, workspaceId))
    },
    [mutateAsync]
  )

  return {
    defaultOrganizationId,
    getPinnedWorkspaceId,
    setDefaultOrganization,
    setDefaultWorkspace,
    isUpdating,
  }
}
