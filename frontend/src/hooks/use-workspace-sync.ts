import { useRef, useState } from "react"
import {
  type ApiError,
  type CatalogMappingSelection,
  type GitBranchInfo,
  type GitCommitInfo,
  type McpIntegrationMappingSelection,
  type PullResult,
  type SecretStoreMappingSelection,
  type SyncOperationRead,
  type SyncPushApplyOverrides,
  type SyncPushResult,
  type VcsProvider,
  type WorkflowSyncPullRequest,
  type WorkspaceSyncExportPreview,
  type WorkspaceSyncExportRequest_Input as WorkspaceSyncExportRequest,
  workflowsCreateSyncOperation,
  workflowsListWorkflowBranches,
  workflowsListWorkflowCommits,
} from "@/client"
import {
  handleSyncMutationError,
  useSyncOperation,
  useSyncOperationWaiter,
} from "@/hooks/use-sync-operation"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { sendSyncOperationCommand } from "@/lib/workspace-sync-command"

import {
  expireSyncOperation,
  invalidateWorkspaceSyncResources,
  isTransientSyncError,
  observeSyncOperation,
} from "@/lib/workspace-sync-operations"

export { invalidateWorkspaceSyncResources } from "@/lib/workspace-sync-operations"

interface WorkflowPullOptions {
  commit_sha: string
  dry_run?: boolean
  sync_schedules?: boolean
  catalog_mappings?: CatalogMappingSelection[]
  mcp_integration_mappings?: McpIntegrationMappingSelection[]
  secret_store_mappings?: SecretStoreMappingSelection[]
}

/**
 * Hook for pulling workspace config from Git repositories.
 */
export function useWorkflowSync(workspaceId: string) {
  const queryClient = useQueryClient()
  const wait = useSyncOperationWaiter(workspaceId)
  const [previewOperationId, setPreviewOperationId] = useState<string>()
  const { data: observedPreviewOperation, error: previewOperationError } =
    useSyncOperation(workspaceId, previewOperationId)
  const previewOperation =
    observedPreviewOperation &&
    (!previewOperationError || isTransientSyncError(previewOperationError))
      ? expireSyncOperation(observedPreviewOperation)
      : undefined
  const prepared = useRef<{ id: string; key: string } | null>(null)
  const pendingPreview = useRef<{ id: string; key: string } | null>(null)

  // Mutation for pulling workspace config
  const {
    mutateAsync: pullWorkflows,
    isPending: pullWorkflowsIsPending,
    error: pullWorkflowsError,
  } = useMutation({
    mutationFn: async (options: WorkflowPullOptions): Promise<PullResult> => {
      const requestBody: WorkflowSyncPullRequest = {
        commit_sha: options.commit_sha,
        sync_schedules: options.sync_schedules ?? false,
        ...(options.catalog_mappings?.length
          ? { catalog_mappings: options.catalog_mappings }
          : {}),
        ...(options.mcp_integration_mappings?.length
          ? { mcp_integration_mappings: options.mcp_integration_mappings }
          : {}),
        ...(options.secret_store_mappings?.length
          ? { secret_store_mappings: options.secret_store_mappings }
          : {}),
      }

      const key = JSON.stringify(requestBody)
      let operation: SyncOperationRead
      if (options.dry_run) {
        if (!pendingPreview.current || pendingPreview.current.key !== key) {
          pendingPreview.current = { key, id: crypto.randomUUID() }
        }
        const started = await workflowsCreateSyncOperation({
          workspaceId,
          requestBody: {
            id: pendingPreview.current.id,
            direction: "pull",
            pull: requestBody,
          },
        })
        queryClient.invalidateQueries({
          queryKey: ["sync-operations", workspaceId],
        })
        observeSyncOperation(queryClient, workspaceId, started)
        operation = await wait(started.id)
        observeSyncOperation(queryClient, workspaceId, operation)
        pendingPreview.current = null
        prepared.current = { id: operation.id, key }
        setPreviewOperationId(operation.id)
      } else {
        if (!prepared.current || prepared.current.key !== key)
          throw new Error("Preview these changes before applying")
        const cached = queryClient.getQueryState<SyncOperationRead>([
          "sync-operation",
          workspaceId,
          prepared.current.id,
        ])
        if (
          !cached?.data ||
          expireSyncOperation(cached.data).status !== "ready" ||
          (cached.error && !isTransientSyncError(cached.error))
        ) {
          throw new Error(
            "Preview expired or is no longer ready. Preview these changes again before applying."
          )
        }
        const started = await sendSyncOperationCommand(
          workspaceId,
          cached.data,
          "apply"
        )
        queryClient.invalidateQueries({
          queryKey: ["sync-operations", workspaceId],
        })
        observeSyncOperation(queryClient, workspaceId, started)
        operation = await wait(started.id)
        observeSyncOperation(queryClient, workspaceId, operation)
      }
      const response = options.dry_run ? operation.preview : operation.result
      if (!response || !("workflows_found" in response))
        throw new Error(operation.error ?? "Sync did not complete")
      return response
    },
    onError: handleSyncMutationError,
    onSuccess: (result) => {
      const importedCount = result.resource_counts
        ? Object.values(result.resource_counts).reduce(
            (total, count) => total + count.imported,
            0
          )
        : result.workflows_imported

      if (result.success && importedCount > 0) {
        invalidateWorkspaceSyncResources(queryClient, workspaceId)
      }
    },
  })

  return {
    previewOperation,
    pullWorkflows,
    pullWorkflowsIsPending,
    pullWorkflowsError,
  }
}

/**
 * Hook for exporting workspace config specs to Git.
 */
export function useWorkspaceSyncExport(workspaceId: string) {
  const wait = useSyncOperationWaiter(workspaceId)
  const queryClient = useQueryClient()
  const {
    mutateAsync: exportWorkspace,
    isPending: exportWorkspaceIsPending,
    error: exportWorkspaceError,
  } = useMutation({
    mutationFn: async ({
      operationId,
      push,
    }: {
      operationId: string
      push?: SyncPushApplyOverrides
    }): Promise<SyncPushResult> => {
      const prepared = queryClient.getQueryData<SyncOperationRead>([
        "sync-operation",
        workspaceId,
        operationId,
      ])
      if (!prepared || expireSyncOperation(prepared).status !== "ready")
        throw new Error("Preview expired or is no longer ready")
      const started = await sendSyncOperationCommand(
        workspaceId,
        prepared,
        "apply",
        push ? { push } : undefined
      )
      queryClient.invalidateQueries({
        queryKey: ["sync-operations", workspaceId],
      })
      observeSyncOperation(queryClient, workspaceId, started)
      const operation = await wait(started.id)
      observeSyncOperation(queryClient, workspaceId, operation)
      if (!operation.result || !("commit" in operation.result))
        throw new Error(operation.error ?? "Push did not complete")
      return operation.result
    },
    onError: handleSyncMutationError,
  })
  return { exportWorkspace, exportWorkspaceIsPending, exportWorkspaceError }
}

interface ExportPreviewOptions {
  push?: WorkspaceSyncExportRequest
  compareRef?: string
  provider?: VcsProvider
  isCreatingBranch?: boolean
}

/**
 * Hook for previewing which resources an export would commit.
 *
 * Runs a read-only projection so the push dialog can show an accurate count of
 * the resources that will be committed before the user confirms.
 */
export function useWorkspaceSyncExportPreview(
  workspaceId: string,
  {
    push,
    compareRef,
    provider = "github",
    isCreatingBranch = false,
  }: ExportPreviewOptions
) {
  const queryClient = useQueryClient()
  // Key the prepared preview by content-affecting inputs only. Delivery-time
  // fields (commit message, PR mode, and new branch names) are sent on apply.
  const previewScope = push
    ? {
        targetBranch: isCreatingBranch ? null : push.branch,
        resources: push.resources,
        include_schedules: push.include_schedules,
        package_include: push.package_include,
      }
    : undefined
  const key = JSON.stringify([workspaceId, previewScope, compareRef, provider])
  const pendingRequest = useRef<{ key: string; id: string } | null>(null)
  const [accepted, setAccepted] = useState<{ key: string; id: string }>()
  const creation = useMutation({
    mutationFn: ({ id }: { id: string; key: string }) => {
      if (!push)
        throw new Error("Select a target branch and commit message first")
      return workflowsCreateSyncOperation({
        workspaceId,
        requestBody: { id, direction: "push", push, compare_ref: compareRef },
      })
    },
    onSuccess: (operation, request) => {
      pendingRequest.current = null
      setAccepted({ key: request.key, id: operation.id })
      observeSyncOperation(queryClient, workspaceId, operation)
      void queryClient.invalidateQueries({
        queryKey: ["sync-operations", workspaceId],
      })
    },
  })
  const operationId = accepted?.key === key ? accepted.id : undefined
  const poll = useSyncOperation(workspaceId, operationId)
  const operation = poll.data ? expireSyncOperation(poll.data) : undefined
  const preview =
    !creation.isPending &&
    !creation.error &&
    !poll.error &&
    operation?.status === "ready"
      ? operation
      : undefined

  function refetchPreview() {
    if (
      operationId &&
      operation?.status !== "expired" &&
      poll.error &&
      isTransientSyncError(poll.error)
    ) {
      void poll.refetch()
      return
    }
    // A user may start fresh after a permanent read failure. Temporary read
    // failures keep the accepted operation; ambiguous POST failures reuse its ID.
    setAccepted(undefined)
    if (!pendingRequest.current || pendingRequest.current.key !== key) {
      pendingRequest.current = { key, id: crypto.randomUUID() }
    }
    creation.mutate(pendingRequest.current)
  }

  let operationError: Error | null = null
  if (operation?.status === "expired") {
    operationError = new Error(
      "Preview expired. Refresh the preview before pushing."
    )
  } else if (
    operation?.status === "failed" &&
    // Apply failures belong to the push itself, not the preview.
    !["applying", "finishing"].includes(operation.stage)
  ) {
    operationError = new Error(operation.error ?? "Preview did not complete")
  }

  return {
    preview: preview?.preview as WorkspaceSyncExportPreview | undefined,
    previewOperationId: preview?.id,
    previewDiffCount: preview?.diff_count ?? 0,
    previewIsLoading:
      creation.isPending ||
      Boolean(
        operationId &&
          !poll.error &&
          (!operation || ["queued", "running"].includes(operation.status))
      ),
    previewError: creation.error ?? operationError ?? poll.error,
    refetchPreview,
  }
}

/**
 * Hook for fetching Git repository branches.
 */
export function useRepositoryBranches(
  workspaceId: string,
  options?: {
    gitRepoUrl?: string
    provider?: VcsProvider
    limit?: number
    enabled?: boolean
  }
) {
  const provider = options?.provider ?? "github"
  const {
    data: branches,
    isLoading: branchesIsLoading,
    error: branchesError,
  } = useQuery<GitBranchInfo[], ApiError>({
    queryKey: [
      "workflow-sync-branches",
      workspaceId,
      options?.gitRepoUrl ?? "__workspace_repo__",
      provider,
      options?.limit ?? 200,
    ],
    queryFn: async (): Promise<GitBranchInfo[]> => {
      if (!workspaceId) {
        throw new Error("Workspace ID is required")
      }

      return await workflowsListWorkflowBranches({
        limit: options?.limit ?? 200,
        workspaceId,
      })
    },
    enabled: !!(workspaceId && options?.enabled !== false),
    staleTime: 5 * 60 * 1000,
  })

  return {
    branches,
    branchesIsLoading,
    branchesError,
  }
}

/**
 * Hook for fetching Git repository commits
 */
export function useRepositoryCommits(
  workspaceId: string,
  options?: {
    gitRepoUrl?: string
    provider?: VcsProvider
    branch?: string
    limit?: number
    enabled?: boolean
  }
) {
  const provider = options?.provider ?? "github"
  const {
    data: commits,
    isLoading: commitsIsLoading,
    error: commitsError,
  } = useQuery<GitCommitInfo[]>({
    queryKey: [
      "repository_commits",
      workspaceId,
      options?.gitRepoUrl ?? "__workspace_repo__",
      provider,
      options?.branch ?? "main",
      options?.limit ?? 10,
    ],
    queryFn: async (): Promise<GitCommitInfo[]> => {
      if (!workspaceId) {
        throw new Error("Workspace ID is required")
      }

      const response = await workflowsListWorkflowCommits({
        branch: options?.branch ?? "main",
        limit: options?.limit ?? 10,
        workspaceId,
      })

      return response
    },
    enabled: !!(workspaceId && options?.enabled !== false),
    staleTime: 5 * 60 * 1000, // 5 minutes
  })

  return {
    commits,
    commitsIsLoading,
    commitsError,
  }
}
