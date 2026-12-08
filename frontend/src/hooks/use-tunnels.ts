"use client"

import {
  type ManagedTunnelCreate,
  type ManagedTunnelCreated,
  type NativeTunnelCreate,
  type NativeTunnelCreated,
  type NativeTunnelEnrollment,
  type TunnelAvailabilityRead,
  type TunnelDetailRead,
  type TunnelGatewayKeyRead,
  type TunnelRead,
  type TunnelStatusRead,
  type TunnelUpdate,
  tunnelsCreateManagedTunnel,
  tunnelsCreateNativeTunnel,
  tunnelsDeleteTunnel,
  tunnelsGetTunnel,
  tunnelsGetTunnelAvailability,
  tunnelsGetTunnelStatus,
  tunnelsIssueTunnelEnrollCode,
  tunnelsIssueTunnelGatewayKey,
  tunnelsListTunnels,
  tunnelsUpdateTunnel,
} from "@/client"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

function tunnelsQueryKey(workspaceId: string) {
  return ["workspace-tunnels", workspaceId] as const
}

/**
 * Whether this deployment can run tunnel gateways, which provider new tunnels
 * use (`pangolin` on Kubernetes, `native` with the tunnel server), and if not
 * available, the API's reason naming the setting to change.
 */
export function useTunnelAvailability(
  workspaceId: string,
  { enabled = true }: { enabled?: boolean } = {}
): Partial<TunnelAvailabilityRead> {
  const { data } = useQuery({
    queryKey: ["workspace-tunnels-availability", workspaceId] as const,
    queryFn: async () => await tunnelsGetTunnelAvailability({ workspaceId }),
    enabled: enabled && Boolean(workspaceId),
    staleTime: Number.POSITIVE_INFINITY,
  })
  return {
    available: data?.available,
    provider: data?.provider,
    reason: data?.reason,
  }
}

/** Lists a workspace's tunnels and exposes the tunnel mutations. */
export function useTunnels(
  workspaceId: string,
  { enabled = true }: { enabled?: boolean } = {}
) {
  const queryClient = useQueryClient()
  const {
    data: response,
    isLoading,
    error,
  } = useQuery({
    queryKey: tunnelsQueryKey(workspaceId),
    queryFn: async () => await tunnelsListTunnels({ workspaceId, limit: 100 }),
    enabled: enabled && Boolean(workspaceId),
  })

  function invalidate() {
    return queryClient.invalidateQueries({
      queryKey: tunnelsQueryKey(workspaceId),
    })
  }

  const createManaged = useMutation<
    ManagedTunnelCreated,
    Error,
    ManagedTunnelCreate
  >({
    mutationFn: async (requestBody) =>
      await tunnelsCreateManagedTunnel({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })

  const createNative = useMutation<
    NativeTunnelCreated,
    Error,
    NativeTunnelCreate
  >({
    mutationFn: async (requestBody) =>
      await tunnelsCreateNativeTunnel({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })

  const issueEnrollCode = useMutation<NativeTunnelEnrollment, Error, string>({
    mutationFn: async (tunnelId) =>
      await tunnelsIssueTunnelEnrollCode({ workspaceId, tunnelId }),
  })

  const update = useMutation<
    TunnelRead,
    Error,
    { tunnelId: string; requestBody: TunnelUpdate }
  >({
    mutationFn: async ({ tunnelId, requestBody }) =>
      await tunnelsUpdateTunnel({ workspaceId, tunnelId, requestBody }),
    onSuccess: invalidate,
  })

  const remove = useMutation<void, Error, string>({
    mutationFn: async (tunnelId) =>
      await tunnelsDeleteTunnel({ workspaceId, tunnelId }),
    onSuccess: invalidate,
  })

  const issueGatewayKey = useMutation<TunnelGatewayKeyRead, Error, string>({
    mutationFn: async (tunnelId) =>
      await tunnelsIssueTunnelGatewayKey({ workspaceId, tunnelId }),
    onSuccess: invalidate,
  })

  return {
    tunnels: response?.items ?? [],
    isLoading,
    error,
    createManagedTunnel: createManaged.mutateAsync,
    createNativeTunnel: createNative.mutateAsync,
    createPending: createManaged.isPending || createNative.isPending,
    updateTunnel: update.mutateAsync,
    updatePending: update.isPending,
    deleteTunnel: remove.mutateAsync,
    deletePending: remove.isPending,
    issueGatewayKey: issueGatewayKey.mutateAsync,
    issueGatewayKeyPending: issueGatewayKey.isPending,
    issueEnrollCode: issueEnrollCode.mutateAsync,
    issueEnrollCodePending: issueEnrollCode.isPending,
  }
}

/** Reads a tunnel and the MCP integrations, agents and workflows using it. */
export function useTunnelDetail(
  workspaceId: string,
  tunnelId: string | null | undefined
) {
  return useQuery<TunnelDetailRead, Error>({
    queryKey: [...tunnelsQueryKey(workspaceId), tunnelId, "detail"],
    queryFn: async () =>
      await tunnelsGetTunnel({ workspaceId, tunnelId: tunnelId ?? "" }),
    enabled: Boolean(workspaceId && tunnelId),
    staleTime: 0,
  })
}

/** Polls the live status of one tunnel's site and gateway. */
export function useTunnelStatus(
  workspaceId: string,
  tunnelId: string,
  { enabled = true }: { enabled?: boolean } = {}
) {
  return useQuery<TunnelStatusRead, Error>({
    queryKey: [...tunnelsQueryKey(workspaceId), tunnelId, "status"],
    queryFn: async () =>
      await tunnelsGetTunnelStatus({ workspaceId, tunnelId }),
    enabled,
    refetchInterval: 30_000,
    retry: false,
  })
}
