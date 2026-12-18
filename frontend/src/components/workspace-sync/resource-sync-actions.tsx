"use client"

import {
  ArrowRightIcon,
  ArrowUpRightIcon,
  GitBranchIcon,
  GitPullRequestIcon,
  LayersIcon,
} from "lucide-react"
import Link from "next/link"
import { type ReactNode, useEffect, useMemo, useState } from "react"
import type { ResourceRef, SyncResourceType, VcsProvider } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Skeleton } from "@/components/ui/skeleton"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import {
  getWorkspaceSyncBaseBranch,
  useWorkspaceSyncBranchTarget,
  WorkspaceSyncBranchSelector,
} from "@/components/workspace-sync/branch-target-selector"
import { ExportErrorMessage } from "@/components/workspace-sync/export-error"
import { PACKAGE_INCLUDE_FILENAME } from "@/components/workspace-sync/package-picker"
import {
  formatResourceTotal,
  getWorkspaceSyncPreviewResourceTotal,
} from "@/components/workspace-sync/push-resource-manifest"
import {
  getReviewRequestAbbreviation,
  getReviewRequestLabel,
  getWorkspaceSyncPushButtonLabel,
  getWorkspaceSyncPushOutcome,
  getWorkspaceSyncPushResultLabel,
  getWorkspaceSyncPushWarning,
  WorkspaceSyncPushWarning,
} from "@/components/workspace-sync/push-target-policy"
import { PushResourcePreview } from "@/components/workspace-sync/resource-diff-review"
import { useWorkspacePackage } from "@/components/workspace-sync/use-workspace-package"
import { WorkspacePushExplanation } from "@/components/workspace-sync/workspace-push-explanation"
import { useEntitlements } from "@/hooks/use-entitlements"
import { SyncOperationWaitCancelled } from "@/hooks/use-sync-operation"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import {
  useRepositoryBranches,
  useWorkspaceSyncExport,
  useWorkspaceSyncExportPreview,
} from "@/hooks/use-workspace-sync"
import { getRepoDisplayName } from "@/lib/git"
import { useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

interface WorkspaceResourceSyncActionsProps {
  label: string
  branchSlug: string
  resources: SyncResourceType[]
  disabled?: boolean
}

export function WorkspaceResourceSyncActions({
  label,
  branchSlug,
  resources,
  disabled = false,
}: WorkspaceResourceSyncActionsProps) {
  const workspaceId = useWorkspaceId()
  const { data: previewRevision } = useQuery({
    queryKey: ["workspace-sync-preview-revision", workspaceId],
    queryFn: () => 0,
    initialData: 0,
    enabled: false,
  })
  const canSyncWorkspace = useScopeCheck("workspace_sync:push")
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const canPushWorkspaceSync =
    canSyncWorkspace === true &&
    !entitlementsLoading &&
    hasEntitlement("git_sync")
  const { workspace } = useWorkspaceDetails()
  const [open, setOpen] = useState(false)
  const [exportMessage, setExportMessage] = useState(`Push ${label}`)
  const { exportWorkspace, exportWorkspaceIsPending } =
    useWorkspaceSyncExport(workspaceId)
  const gitRepoUrl = workspace?.settings?.git_repo_url || undefined
  const provider: VcsProvider = workspace?.settings?.git_provider ?? "github"
  const {
    branches: repoBranches,
    branchesIsLoading,
    branchesError,
  } = useRepositoryBranches(workspaceId, {
    enabled: open && Boolean(workspace?.settings?.git_repo_url),
    gitRepoUrl,
    provider,
    limit: 200,
  })

  // The managed resources source always pushes its whole package, so a push
  // scoped to one resource type does not apply there. Only checked once the
  // dialog opens, since reading the package reads the repository.
  const { isSource, workspacePackageIsLoading, workspacePackageError } =
    useWorkspacePackage(workspaceId, {
      enabled: open && Boolean(gitRepoUrl),
    })
  const showPackageNotice = isSource && Boolean(gitRepoUrl)
  const resourceRefs = useMemo<ResourceRef[]>(
    () => resources.map((resourceType) => ({ resource_type: resourceType })),
    [resources]
  )
  const {
    branch: exportBranch,
    setBranch: setExportBranch,
    isCreatingBranch,
    selectBranch: selectExportBranch,
    resetBranchCreation,
    hasBranches,
  } = useWorkspaceSyncBranchTarget({
    branches: repoBranches,
    newBranchPrefix: `sync/${branchSlug}`,
  })

  const repoName = getRepoDisplayName(gitRepoUrl)
  const baseBranch = getWorkspaceSyncBaseBranch(gitRepoUrl, repoBranches)
  const targetBranch = exportBranch.trim()
  const isExistingTargetBranch = Boolean(
    targetBranch &&
      repoBranches?.some((candidate) => candidate.name === targetBranch)
  )
  const effectiveIsCreatingBranch = isCreatingBranch && !isExistingTargetBranch
  const compareRef = effectiveIsCreatingBranch
    ? baseBranch
    : targetBranch || undefined
  const pushOutcome = getWorkspaceSyncPushOutcome({
    mode: "pull-request",
    targetBranch,
    defaultBranch: baseBranch,
    isCreatingBranch: effectiveIsCreatingBranch,
  })
  const {
    preview,
    previewOperationId,
    previewDiffCount,
    previewIsLoading,
    previewError,
    refetchPreview,
  } = useWorkspaceSyncExportPreview(workspaceId, {
    push: {
      message: exportMessage,
      branch: targetBranch,
      create_pr: pushOutcome.createPr,
      pr_base_branch: baseBranch,
      resources: resourceRefs,
      include_schedules: false,
    },
    compareRef,
    provider,
    isCreatingBranch: effectiveIsCreatingBranch,
  })
  const [previewRequested, setPreviewRequested] = useState(false)
  const visiblePreview = previewRequested ? preview : undefined
  const visiblePreviewIsLoading = previewRequested && previewIsLoading
  // The projection pulls in the dependency closure (e.g. secrets a workflow
  // references), so the honest "Source" total spans every type, not just the
  // types the button requested.
  const totalResourceCount =
    getWorkspaceSyncPreviewResourceTotal(visiblePreview)
  const pushWarning = getWorkspaceSyncPushWarning({
    outcome: pushOutcome,
    defaultBranch: baseBranch,
    allowDirectPush: false,
    provider,
  })
  const reviewRequestLabel = getReviewRequestLabel(provider)
  const reviewRequestTitle =
    reviewRequestLabel === "merge request" ? "Merge request" : "Pull request"
  const previewErrorMessage = previewError ? (
    <ExportErrorMessage error={previewError} workspaceId={workspaceId} />
  ) : undefined
  const exportDisabled =
    isSource ||
    workspacePackageIsLoading ||
    // Unknown source status: a source workspace would push its whole package.
    Boolean(workspacePackageError) ||
    !previewOperationId ||
    !previewRequested ||
    previewIsLoading ||
    !gitRepoUrl ||
    exportWorkspaceIsPending ||
    branchesIsLoading ||
    (!hasBranches && !isCreatingBranch) ||
    pushOutcome.isPullRequestBlocked ||
    targetBranch === "" ||
    exportMessage.trim() === ""

  useEffect(() => {
    if (!open) {
      return
    }
    resetBranchCreation()
    setExportMessage(`Push ${label}`)
    setPreviewRequested(false)
  }, [label, open, resetBranchCreation])

  useEffect(() => {
    setPreviewRequested(false)
  }, [compareRef, isCreatingBranch, provider, previewRevision])

  if (!canPushWorkspaceSync) {
    return null
  }

  async function handleExport() {
    if (!gitRepoUrl) {
      return
    }

    try {
      if (exportDisabled || !previewOperationId) return
      const result = await exportWorkspace({
        operationId: previewOperationId,
        push: {
          message: exportMessage.trim(),
          branch: targetBranch,
          create_pr: pushOutcome.createPr,
        },
      })
      const prUrl = result.commit.pr_url
      toast({
        title: prUrl ? `${reviewRequestTitle} ready` : "Push complete",
        description: result.commit.message ?? result.commit.sha ?? undefined,
        action: prUrl
          ? {
              children: `View ${getReviewRequestAbbreviation(provider)}`,
              href: prUrl,
            }
          : undefined,
      })
      setOpen(false)
    } catch (error) {
      if (error instanceof SyncOperationWaitCancelled) return
      toast({
        title: "Push failed",
        description: (
          <ExportErrorMessage error={error} workspaceId={workspaceId} />
        ),
        variant: "destructive",
      })
    }
  }

  function handlePreview() {
    if (!compareRef) {
      return
    }
    setPreviewRequested(true)
    void refetchPreview()
  }

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          className="h-7 gap-1.5 bg-background"
          disabled={disabled}
        >
          <GitBranchIcon className="size-3.5" />
          Push
        </Button>
      </DialogTrigger>
      <DialogContent size="md" className="max-w-2xl">
        <DialogHeader className="flex-row items-start gap-3 space-y-0">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg border border-primary/20 bg-primary/10 text-primary">
            <GitBranchIcon className="size-[18px]" />
          </div>
          <div className="min-w-0 space-y-1">
            <DialogTitle className="text-base">Push {label}</DialogTitle>
            <DialogDescription>
              {describePush({ gitRepoUrl, label })}
            </DialogDescription>
          </div>
        </DialogHeader>
        <DialogBody>
          {gitRepoUrl && !showPackageNotice ? (
            <div className="space-y-5">
              {resources.includes("workflow") && <WorkspacePushExplanation />}
              <PushFlow
                total={totalResourceCount}
                isLoading={visiblePreviewIsLoading}
                targetBranch={targetBranch}
                defaultBranch={baseBranch}
                outcome={pushOutcome}
                provider={provider}
              />

              <PushResourcePreview
                workspaceId={workspaceId}
                operationId={previewOperationId}
                diffCount={previewDiffCount}
                preview={visiblePreview}
                isLoading={visiblePreviewIsLoading}
                compareRef={compareRef}
                errorMessage={
                  previewRequested ? previewErrorMessage : undefined
                }
                hasRequestedPreview={previewRequested}
                onRequestPreview={handlePreview}
              />

              <div className="space-y-2">
                <label
                  className="text-sm font-medium"
                  htmlFor={`sync-message-${branchSlug}`}
                >
                  Commit message
                </label>
                <Textarea
                  id={`sync-message-${branchSlug}`}
                  className="min-h-[64px] resize-none text-sm"
                  value={exportMessage}
                  onChange={(event) => setExportMessage(event.target.value)}
                />
              </div>

              <div className="space-y-2">
                <label
                  className="text-sm font-medium"
                  htmlFor={`sync-branch-${branchSlug}`}
                >
                  Target branch
                </label>
                <WorkspaceSyncBranchSelector
                  id={`sync-branch-${branchSlug}`}
                  branches={repoBranches}
                  branch={exportBranch}
                  isCreatingBranch={isCreatingBranch}
                  branchesIsLoading={branchesIsLoading}
                  hasBranches={hasBranches}
                  branchesError={branchesError}
                  newBranchPlaceholder={`sync/${branchSlug}`}
                  onSelectBranch={selectExportBranch}
                  onBranchChange={setExportBranch}
                  showNoBranchesMessage={Boolean(gitRepoUrl)}
                />
                <WorkspaceSyncPushWarning
                  warning={pushWarning}
                  blocked={pushOutcome.isPullRequestBlocked}
                />
                {workspacePackageError && (
                  <p className="text-xs text-destructive">
                    Could not check whether this workspace is the managed
                    resources source, so pushing is off. Close and reopen this
                    dialog to try again.
                  </p>
                )}
              </div>
            </div>
          ) : (
            <div className="space-y-3">
              {showPackageNotice && (
                <p className="text-sm text-muted-foreground">
                  This workspace is the managed resources source. Every push
                  exports the whole package listed in{" "}
                  {`${PACKAGE_INCLUDE_FILENAME},`} so pushing one resource type
                  is off. Choose the package and push it from the Git sync page.
                </p>
              )}
              <Button asChild variant="outline" size="sm" className="gap-1.5">
                <Link
                  href={`/workspaces/${workspaceId}/git-sync`}
                  onClick={() => setOpen(false)}
                >
                  Open Git sync
                  <ArrowUpRightIcon className="size-3.5" />
                </Link>
              </Button>
            </div>
          )}
        </DialogBody>
        <DialogFooter className="gap-3 sm:justify-between">
          <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground">
            {repoName ? (
              <>
                <GitBranchIcon className="size-3.5 shrink-0" />
                <span className="truncate">{repoName}</span>
              </>
            ) : null}
          </span>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              onClick={handleExport}
              disabled={exportDisabled}
              className="gap-1.5"
            >
              {pushOutcome.createPr ? (
                <GitPullRequestIcon className="size-4" />
              ) : (
                <GitBranchIcon className="size-4" />
              )}
              {getWorkspaceSyncPushButtonLabel({
                outcome: pushOutcome,
                isCreatingBranch,
                isPending: exportWorkspaceIsPending,
                provider,
              })}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

interface PushFlowProps {
  total: number | undefined
  isLoading: boolean
  targetBranch: string
  defaultBranch: string | undefined
  outcome: ReturnType<typeof getWorkspaceSyncPushOutcome>
  provider: VcsProvider
}

/**
 * Visual source -> branch -> pull request strip describing exactly where the
 * selected resources land when pushed. "Source" reports the full projection
 * total; the manifest below breaks it down by resource type.
 */
function PushFlow({
  total,
  isLoading,
  targetBranch,
  defaultBranch,
  outcome,
  provider,
}: PushFlowProps) {
  return (
    <div className="flex items-stretch gap-2 rounded-lg border bg-muted/30 p-3">
      <FlowNode
        icon={<LayersIcon className="size-3.5" />}
        title="Source"
        value={
          isLoading && total === undefined ? (
            <Skeleton className="h-4 w-16 rounded-sm" />
          ) : (
            formatResourceTotal(total)
          )
        }
      />
      <FlowArrow />
      <FlowNode
        icon={<GitBranchIcon className="size-3.5" />}
        title="Branch"
        value={
          <span className="flex items-center gap-1.5">
            <span className="truncate">{targetBranch || "—"}</span>
            {targetBranch && targetBranch === defaultBranch ? (
              <Badge
                variant="secondary"
                className="h-4 shrink-0 rounded-sm px-1 text-[10px] font-normal"
              >
                default
              </Badge>
            ) : null}
          </span>
        }
      />
      <FlowArrow />
      <FlowNode
        icon={
          outcome.createPr ? (
            <GitPullRequestIcon className="size-3.5" />
          ) : (
            <GitBranchIcon className="size-3.5" />
          )
        }
        title="Result"
        value={getWorkspaceSyncPushResultLabel({
          outcome,
          defaultBranch,
          provider,
        })}
      />
    </div>
  )
}

interface FlowNodeProps {
  icon: ReactNode
  title: string
  value: ReactNode
}

function FlowNode({ icon, title, value }: FlowNodeProps) {
  return (
    <div className="flex min-w-0 flex-1 flex-col gap-1">
      <span className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </span>
      <span className="flex min-w-0 items-center gap-1.5 text-sm font-medium">
        <span className="shrink-0 text-muted-foreground">{icon}</span>
        <span className="truncate">{value}</span>
      </span>
    </div>
  )
}

function FlowArrow() {
  return (
    <div className="flex shrink-0 items-center self-center text-muted-foreground/60">
      <ArrowRightIcon className="size-4" />
    </div>
  )
}

interface DescribePushOptions {
  gitRepoUrl: string | undefined
  label: string
}

/**
 * Short header sentence; the flow strip carries the branch and PR specifics.
 */
function describePush({ gitRepoUrl, label }: DescribePushOptions): string {
  if (!gitRepoUrl) {
    return "Connect a Git repository on the Git sync page first."
  }
  return `Commit all ${label} in this workspace to the selected Git branch.`
}
