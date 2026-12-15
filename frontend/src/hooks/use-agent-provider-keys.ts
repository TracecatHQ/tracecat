"use client"

import {
  type AgentPresetReadMinimal,
  type AgentProviderKeyBindingRead,
  type AgentProviderKeyRead,
  type AgentProviderKeyWorkspaceFallbackRead,
  type ApiError,
  agentPresetsListAgentPresets,
  getAgentProviderKeyWorkspaceFallback,
  getWorkspaceModelAccess,
  listAgentProviderKeyBindings,
  listAgentProviderKeys,
  type WorkspaceAgentModelAccessRead,
} from "@/client"
import { retryHandler } from "@/lib/errors"
import { useQueries, useQuery } from "@/lib/query"

const PAGE_SIZE = 100

/** Query keys the provider key views read; invalidate them after a write. */
export const PROVIDER_KEY_QUERY_KEYS = {
  keys: ["agent-provider-keys"],
  bindings: ["agent-provider-key-bindings"],
  fallback: ["agent-provider-key-workspace-fallback"],
} as const

/** The query key of a workspace's model access, shared with workspace settings. */
export function workspaceModelAccessQueryKey(workspaceId?: string) {
  return ["workspace", workspaceId, "agent-model-access"] as const
}

async function fetchAllKeys(): Promise<AgentProviderKeyRead[]> {
  const items: AgentProviderKeyRead[] = []
  let cursor: string | undefined
  do {
    const page = await listAgentProviderKeys({ cursor, limit: PAGE_SIZE })
    items.push(...page.items)
    cursor = page.next_cursor ?? undefined
  } while (cursor)
  return items
}

async function fetchAllBindings(): Promise<AgentProviderKeyBindingRead[]> {
  const items: AgentProviderKeyBindingRead[] = []
  let cursor: string | undefined
  do {
    const page = await listAgentProviderKeyBindings({
      cursor,
      limit: PAGE_SIZE,
    })
    items.push(...page.items)
    cursor = page.next_cursor ?? undefined
  } while (cursor)
  return items
}

/** Every named provider key in the organization, without values. */
export function useAgentProviderKeys() {
  const { data, isLoading, error } = useQuery<AgentProviderKeyRead[], ApiError>(
    {
      queryKey: PROVIDER_KEY_QUERY_KEYS.keys,
      queryFn: fetchAllKeys,
      retry: retryHandler,
    }
  )
  return { keys: data, keysLoading: isLoading, keysError: error }
}

/** Every provider key binding in the organization. */
export function useAgentProviderKeyBindings() {
  const { data, isLoading, error } = useQuery<
    AgentProviderKeyBindingRead[],
    ApiError
  >({
    queryKey: PROVIDER_KEY_QUERY_KEYS.bindings,
    queryFn: fetchAllBindings,
    retry: retryHandler,
  })
  return { bindings: data, bindingsLoading: isLoading, bindingsError: error }
}

/** Whether a workspace may use the organization's default credentials. */
export function useAgentProviderKeyWorkspaceFallback(workspaceId?: string) {
  const { data, isLoading, error } = useQuery<
    AgentProviderKeyWorkspaceFallbackRead,
    ApiError
  >({
    queryKey: [...PROVIDER_KEY_QUERY_KEYS.fallback, workspaceId],
    queryFn: async () => {
      if (!workspaceId) {
        throw new Error("workspaceId is required")
      }
      return await getAgentProviderKeyWorkspaceFallback({ workspaceId })
    },
    enabled: Boolean(workspaceId),
    retry: retryHandler,
  })
  return {
    fallback: data,
    fallbackLoading: isLoading,
    fallbackError: error,
  }
}

/** A workspace's model subset and the organization models it can use. */
export function useWorkspaceModelAccess(workspaceId?: string) {
  const { data, isLoading, error } = useQuery<
    WorkspaceAgentModelAccessRead,
    ApiError
  >({
    queryKey: workspaceModelAccessQueryKey(workspaceId),
    queryFn: async () => {
      if (!workspaceId) {
        throw new Error("workspaceId is required")
      }
      return await getWorkspaceModelAccess({ workspaceId })
    },
    enabled: Boolean(workspaceId),
    retry: retryHandler,
  })
  return {
    modelAccess: data,
    modelAccessLoading: isLoading,
    modelAccessError: error,
  }
}

/** Presets of several workspaces, keyed by workspace ID once each loads. */
export function usePresetsByWorkspace(workspaceIds: readonly string[]) {
  const results = useQueries({
    queries: workspaceIds.map((workspaceId) => ({
      queryKey: ["agent-presets", workspaceId, { useInChat: undefined }],
      queryFn: async (): Promise<AgentPresetReadMinimal[]> =>
        await agentPresetsListAgentPresets({ workspaceId }),
      retry: retryHandler,
    })),
  })
  const presetsByWorkspace = new Map<string, AgentPresetReadMinimal[]>()
  results.forEach((result, index) => {
    const workspaceId = workspaceIds[index]
    if (result.data && workspaceId) {
      presetsByWorkspace.set(workspaceId, result.data)
    }
  })
  return {
    presetsByWorkspace,
    presetsLoading: results.some((result) => result.isLoading),
  }
}
