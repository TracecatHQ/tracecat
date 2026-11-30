"use client"

import {
  type ApiError,
  type MCPAccessStatus,
  type MCPCredentialType,
  type MCPPersonalAccessTokenCreate,
  type MCPPersonalAccessTokenIssueResponse,
  type McpAccessListMcpAccessUsersResponse,
  mcpAccessListMcpAccessUsers,
  mcpPersonalAccessTokensCreateMcpPersonalAccessToken,
  mcpPersonalAccessTokensRevokeMcpPersonalAccessToken,
} from "@/client"
import { useInfiniteQuery, useMutation, useQueryClient } from "@/lib/query"

const MCP_ACCESS_PAGE_SIZE = 50

function workspaceMcpAccessQueryKey(workspaceId: string) {
  return ["workspace-mcp-access", workspaceId] as const
}

/** Server-side filters for the MCP access user list. */
export interface WorkspaceMcpAccessFilters {
  /** Omit to include active and inactive credentials. */
  status?: MCPAccessStatus
  /** Omit to include MCP tokens and OAuth clients. */
  credentialType?: MCPCredentialType
}

/**
 * List users with MCP access to a workspace and manage their MCP tokens.
 *
 * Callers without `workspace:update` only receive their own entry.
 */
export function useWorkspaceMcpAccess(
  workspaceId: string,
  { status, credentialType }: WorkspaceMcpAccessFilters = {}
) {
  const queryClient = useQueryClient()

  const query = useInfiniteQuery<
    McpAccessListMcpAccessUsersResponse,
    ApiError,
    { pages: McpAccessListMcpAccessUsersResponse[] },
    readonly unknown[],
    string | null
  >({
    queryKey: [
      ...workspaceMcpAccessQueryKey(workspaceId),
      status ?? null,
      credentialType ?? null,
    ],
    queryFn: async ({ pageParam }) =>
      await mcpAccessListMcpAccessUsers({
        workspaceId,
        status,
        credentialType,
        limit: MCP_ACCESS_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? null,
    enabled: Boolean(workspaceId),
  })

  function invalidate() {
    return queryClient.invalidateQueries({
      queryKey: workspaceMcpAccessQueryKey(workspaceId),
    })
  }

  const { mutateAsync: createToken, isPending: createPending } = useMutation({
    mutationFn: async (
      requestBody: MCPPersonalAccessTokenCreate
    ): Promise<MCPPersonalAccessTokenIssueResponse> =>
      await mcpPersonalAccessTokensCreateMcpPersonalAccessToken({
        workspaceId,
        requestBody,
      }),
    onSuccess: invalidate,
  })

  const { mutateAsync: revokeToken, isPending: revokePending } = useMutation({
    mutationFn: async (tokenId: string) =>
      await mcpPersonalAccessTokensRevokeMcpPersonalAccessToken({
        workspaceId,
        tokenId,
      }),
    onSuccess: invalidate,
  })

  return {
    users: query.data?.pages.flatMap((page) => page.items) ?? [],
    isLoading: query.isLoading,
    error: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: query.fetchNextPage,
    createToken,
    createPending,
    revokeToken,
    revokePending,
  }
}
