"use client"

import {
  ArrowUpIcon,
  ChevronDownIcon,
  ExternalLinkIcon,
  GitPullRequestIcon,
  Loader2Icon,
} from "lucide-react"
import { useEffect, useState } from "react"
import type { GitBranchInfo, PullResourceDiff, VcsProvider } from "@/client"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import {
  useWorkspaceSyncBranchTarget,
  writeLastPushBranch,
} from "@/components/workspace-sync/branch-target-selector"
import { ExportErrorMessage } from "@/components/workspace-sync/export-error"
import { GitSyncActionBar } from "@/components/workspace-sync/git-sync-action-bar"
import { GitSyncBranchPicker } from "@/components/workspace-sync/git-sync-branch-picker"
import {
  formatChangeCounts,
  GitSyncChangeList,
  GitSyncNotice,
  GitSyncPreviewButton,
  GitSyncPreviewEmpty,
} from "@/components/workspace-sync/git-sync-change-list"
import { GitSyncSchedulesToggle } from "@/components/workspace-sync/git-sync-schedules-toggle"
import {
  PackageSummary,
  usePackageSelection,
} from "@/components/workspace-sync/package-picker"
import { PackagePublishSummary } from "@/components/workspace-sync/package-publish-overview"
import {
  getReviewRequestAbbreviation,
  getReviewRequestLabel,
  getWorkspaceSyncPushOutcome,
  type WorkspaceSyncPushMode,
} from "@/components/workspace-sync/push-target-policy"
import { SyncOperationIndicator } from "@/components/workspace-sync/sync-operation-status"
import {
  useWorkspacePackage,
  WORKSPACE_SYNC_PACKAGE_QUERY_KEY,
} from "@/components/workspace-sync/use-workspace-package"
import { SyncOperationWaitCancelled } from "@/hooks/use-sync-operation"
import {
  useWorkspaceSyncExport,
  useWorkspaceSyncExportPreview,
} from "@/hooks/use-workspace-sync"
import { useQueryClient } from "@/lib/query"

interface GitSyncPushTabProps {
  workspaceId: string
  persistedGitUrl: string
  provider: VcsProvider
  repoBranches: GitBranchInfo[] | undefined
  baseBranch: string | undefined
  branchesIsLoading: boolean
  branchesError: unknown
  /** Changes when a pull lands, since the preview no longer matches. */
  syncRevision: number
}

/**
 * Push composer: the workspace goes into a branch, optionally opening a pull
 * request. The preview lists what is included so it can be skimmed.
 */
export function GitSyncPushTab({
  workspaceId,
  persistedGitUrl,
  provider,
  repoBranches,
  baseBranch,
  branchesIsLoading,
  branchesError,
  syncRevision,
}: GitSyncPushTabProps) {
  const { exportWorkspace, exportWorkspaceIsPending } =
    useWorkspaceSyncExport(workspaceId)
  const queryClient = useQueryClient()

  const [message, setMessage] = useState("Export workspace config")
  const [mode, setMode] = useState<WorkspaceSyncPushMode>("pull-request")
  const [includeSchedules, setIncludeSchedules] = useState(false)
  const [previewRequested, setPreviewRequested] = useState(false)

  // Scoped to the repository so a reconnect never restores another repo's branch.
  const rememberScope = `${workspaceId}:${persistedGitUrl}`
  const { branch, isCreatingBranch, selectBranch, createBranch } =
    useWorkspaceSyncBranchTarget({
      branches: repoBranches,
      newBranchPrefix: "sync/workspace",
      rememberScope,
    })

  const targetBranch = branch.trim()
  // A new branch does not exist yet, so compare against the base branch.
  const compareRef = isCreatingBranch ? baseBranch : targetBranch || undefined
  // An empty repository has no branch to compare against, even when the
  // connection pins one, so preview stays off.
  const repoIsEmpty =
    !branchesIsLoading && !branchesError && repoBranches?.length === 0
  // The managed resources source pushes its package. Its include file is read
  // from the same ref the push compares against.
  const {
    workspacePackage,
    isSource,
    workspacePackageIsFetching,
    workspacePackageError,
  } = useWorkspacePackage(workspaceId, {
    ref: compareRef,
    enabled: Boolean(compareRef) && !repoIsEmpty,
  })
  const sourcePackage = isSource ? workspacePackage : undefined
  const {
    selected: packageSelection,
    setSelected: setPackageSelection,
    isChanged: packageIsChanged,
    packageInclude,
  } = usePackageSelection(sourcePackage)
  const packageIncludeKey = JSON.stringify(packageInclude)
  const outcome = getWorkspaceSyncPushOutcome({
    mode,
    targetBranch,
    defaultBranch: baseBranch,
    isCreatingBranch,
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
      message,
      branch: targetBranch,
      create_pr: outcome.createPr,
      pr_base_branch: baseBranch,
      // Package projections never carry schedules.
      include_schedules: !isSource && includeSchedules,
      // `null` keeps the include file already on the branch.
      ...(isSource ? { package_include: packageInclude } : {}),
    },
    compareRef,
    provider,
    isCreatingBranch,
  })
  // Direct pushes to the sync base or repository default are off.
  const blockedBranch = getBlockedPushBranch({
    targetBranch,
    baseBranch,
    branches: repoBranches,
  })
  const isBlocked = blockedBranch !== undefined
  const reviewRequest = getReviewRequestLabel(provider)
  const reviewRequestShort = getReviewRequestAbbreviation(provider)
  const visiblePreview = previewRequested ? preview : undefined
  const [confirmOpen, setConfirmOpen] = useState(false)
  // Pushes to the repository default are blocked by name, so stay off until
  // the branch list says which branch that is.
  const defaultKnown = repoBranches?.some((candidate) => candidate.is_default)
  const pushDisabled =
    !previewOperationId ||
    !previewRequested ||
    previewIsLoading ||
    // Wait for background package refetches so the push uses fresh data.
    workspacePackageIsFetching ||
    exportWorkspaceIsPending ||
    branchesIsLoading ||
    !baseBranch ||
    !defaultKnown ||
    isBlocked ||
    targetBranch === "" ||
    message.trim() === ""

  function resetPreview() {
    setPreviewRequested(false)
  }
  useEffect(() => {
    resetPreview()
  }, [
    compareRef,
    isCreatingBranch,
    persistedGitUrl,
    provider,
    syncRevision,
    packageIncludeKey,
    includeSchedules,
  ])
  const previewDisabled =
    !compareRef || repoIsEmpty || workspacePackageIsFetching
  function handlePreview() {
    if (previewDisabled || targetBranch === "" || message.trim() === "") return
    setPreviewRequested(true)
    refetchPreview()
  }

  function openPushConfirmation() {
    if (!pushDisabled) {
      setConfirmOpen(true)
    }
  }

  async function handlePush() {
    try {
      if (pushDisabled || !previewOperationId) return
      const result = await exportWorkspace({
        operationId: previewOperationId,
        push: {
          message: message.trim(),
          branch: targetBranch,
          create_pr: outcome.createPr,
        },
      })
      writeLastPushBranch(rememberScope, targetBranch)
      // The new branch now exists, so later previews compare against it.
      if (isCreatingBranch) {
        selectBranch(targetBranch)
      }
      // The push changed the remote: drop the old preview and refetch the
      // branches and commits so a new branch is listed and can be restored.
      resetPreview()
      for (const key of [
        "workflow-sync-branches",
        "repository_commits",
        "workspace-sync-export-preview",
        WORKSPACE_SYNC_PACKAGE_QUERY_KEY,
      ]) {
        void queryClient.invalidateQueries({ queryKey: [key, workspaceId] })
      }
      const prUrl = result.commit.pr_url
      toast({
        title: getPushToastTitle({
          isPackage: Boolean(sourcePackage),
          hasPr: Boolean(prUrl),
          targetBranch,
          reviewRequestShort,
        }),
        description: sourcePackage
          ? "No customer workspace changed. Merge it, then cut a release and deploy it from Admin, Managed Workspaces."
          : (result.commit.message ?? result.commit.sha ?? undefined),
        action: prUrl
          ? {
              "aria-label": `Open ${reviewRequest}`,
              className: "gap-1.5",
              children: (
                <>
                  View {reviewRequestShort}
                  <ExternalLinkIcon className="size-3.5" />
                </>
              ),
              href: prUrl,
            }
          : undefined,
      })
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

  return (
    <>
      <div className="flex flex-1 flex-col">
        {sourcePackage && (
          <div className="px-4 py-3">
            <PackageSummary
              workspacePackage={sourcePackage}
              selected={packageSelection}
              isChanged={packageIsChanged}
              disabled={exportWorkspaceIsPending}
              onApply={setPackageSelection}
            />
          </div>
        )}
        {workspacePackageError && (
          <GitSyncNotice tone="error">
            Could not read the managed resources package:{" "}
            <ExportErrorMessage
              announce={false}
              error={workspacePackageError}
              workspaceId={workspaceId}
            />
          </GitSyncNotice>
        )}
        {sourcePackage?.warnings?.map((warning) => (
          <GitSyncNotice key={warning} tone="warning">
            {warning}
          </GitSyncNotice>
        ))}
        {isBlocked && (
          <GitSyncNotice tone="warning">
            Pushing to {blockedBranch} directly is off. Pick or create another
            branch.
          </GitSyncNotice>
        )}
        {repoIsEmpty && (
          <GitSyncNotice tone="warning">
            This repository has no commits yet. Add a first commit to it, such
            as a README, then preview the push.
          </GitSyncNotice>
        )}
        {previewError && (
          <GitSyncNotice tone="error">
            Could not preview this push:{" "}
            <ExportErrorMessage
              announce={false}
              error={previewError}
              workspaceId={workspaceId}
            />
          </GitSyncNotice>
        )}
        {visiblePreview && sourcePackage && (
          <PackagePublishSummary
            diffs={visiblePreview.resource_diffs ?? []}
            compareRef={compareRef}
          />
        )}
        {visiblePreview ? (
          <GitSyncChangeList
            workspaceId={workspaceId}
            operationId={previewOperationId}
            diffCount={previewDiffCount}
            direction="push"
            summary={
              visiblePreview.resource_diffs?.length
                ? getPushPreviewSummary(
                    visiblePreview.resource_diffs,
                    compareRef
                  )
                : `${previewDiffCount} change(s), compared with ${compareRef ?? "the branch"}`
            }
            resources={visiblePreview.resources ?? []}
            diffs={visiblePreview.resource_diffs ?? []}
            fileCount={visiblePreview.files.length}
          />
        ) : (
          <GitSyncPreviewEmpty
            description={
              sourcePackage
                ? `Preview to see what the package adds and removes, compared with ${compareRef ?? "the branch"}.`
                : `Preview to skim what this push includes, compared with ${compareRef ?? "the branch"}.`
            }
            isLoading={previewIsLoading}
            disabled={previewDisabled}
            onPreview={() => void handlePreview()}
          />
        )}
      </div>

      <GitSyncActionBar
        label="Push actions"
        toolbar={
          <>
            <GitSyncBranchPicker
              branches={repoBranches}
              branch={targetBranch}
              isCreatingBranch={isCreatingBranch}
              baseBranch={baseBranch}
              isLoading={branchesIsLoading}
              hasError={Boolean(branchesError)}
              disabled={exportWorkspaceIsPending}
              placement="footer"
              className="w-auto max-w-72 shrink-0"
              onCreateBranch={createBranch}
              onSelectBranch={selectBranch}
            />
            {!sourcePackage && (
              <GitSyncSchedulesToggle
                direction="push"
                include={includeSchedules}
                disabled={exportWorkspaceIsPending}
                onIncludeChange={setIncludeSchedules}
              />
            )}
          </>
        }
        actions={
          <>
            <SyncOperationIndicator workspaceId={workspaceId} />
            {visiblePreview && (
              <GitSyncPreviewButton
                hasPreview
                isLoading={previewIsLoading}
                disabled={previewDisabled}
                onPreview={() => void handlePreview()}
              />
            )}
            <PushSplitButton
              label={getPushButtonLabel({
                isPackage: Boolean(sourcePackage),
                isBlocked,
                isPending: exportWorkspaceIsPending,
                createPr: outcome.createPr,
                targetBranch,
                reviewRequestShort,
              })}
              mode={mode}
              onModeChange={setMode}
              isPending={exportWorkspaceIsPending}
              disabled={pushDisabled}
              menuDisabled={isBlocked || exportWorkspaceIsPending}
              reviewRequest={reviewRequest}
              reviewRequestShort={reviewRequestShort}
              onPush={openPushConfirmation}
            />
          </>
        }
      >
        <Textarea
          aria-label="Commit message"
          placeholder="Commit message"
          value={message}
          onChange={(event) => setMessage(event.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              (event.metaKey || event.ctrlKey) &&
              !pushDisabled
            ) {
              event.preventDefault()
              openPushConfirmation()
            }
          }}
          className="min-h-[52px] max-h-40 resize-none border-0 bg-transparent px-3 py-2.5 text-sm shadow-none focus-visible:ring-0 [field-sizing:content]"
          rows={2}
        />
      </GitSyncActionBar>
      <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Are you sure?</AlertDialogTitle>
            <AlertDialogDescription>
              {getPushConfirmation({
                isPackage: Boolean(sourcePackage),
                createPr: outcome.createPr,
                fileCount: previewDiffCount,
                targetBranch,
                baseBranch,
                reviewRequest,
                includeSchedules,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={pushDisabled}
              onClick={() => void handlePush()}
            >
              {getPushButtonLabel({
                isPackage: Boolean(sourcePackage),
                isBlocked,
                isPending: false,
                createPr: outcome.createPr,
                targetBranch,
                reviewRequestShort,
              })}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

/**
 * Primary push action with a chevron menu to choose between opening a pull
 * request and pushing only.
 */
function PushSplitButton({
  label,
  mode,
  onModeChange,
  isPending,
  disabled,
  menuDisabled,
  reviewRequest,
  reviewRequestShort,
  onPush,
}: {
  label: string
  mode: WorkspaceSyncPushMode
  onModeChange: (mode: WorkspaceSyncPushMode) => void
  isPending: boolean
  disabled: boolean
  menuDisabled: boolean
  reviewRequest: string
  reviewRequestShort: string
  onPush: () => void
}) {
  return (
    <div className="flex items-center">
      <Button
        type="button"
        size="sm"
        onClick={onPush}
        disabled={disabled}
        className="h-7 shrink-0 gap-1.5 rounded-r-none px-2.5 shadow-none"
      >
        <PushButtonIcon
          isPending={isPending}
          createPr={mode === "pull-request"}
        />
        {label}
      </Button>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            size="sm"
            aria-label="Push options"
            disabled={menuDisabled}
            className="h-7 rounded-l-none border-l border-primary-foreground/30 px-1.5 shadow-none"
          >
            <ChevronDownIcon className="size-3.5" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="end"
          side="top"
          className="w-72 max-h-[var(--radix-dropdown-menu-content-available-height)] overflow-y-auto"
        >
          <DropdownMenuRadioGroup
            value={mode}
            onValueChange={(value) =>
              onModeChange(value as WorkspaceSyncPushMode)
            }
          >
            <DropdownMenuRadioItem value="pull-request" className="items-start">
              <span className="flex flex-col gap-0.5">
                <span className="font-medium">
                  Push and open {reviewRequestShort}
                </span>
                <span className="text-xs text-muted-foreground">
                  Review and merge happen in the {reviewRequest}
                </span>
              </span>
            </DropdownMenuRadioItem>
            <DropdownMenuRadioItem value="direct" className="items-start">
              <span className="flex flex-col gap-0.5">
                <span className="font-medium">Push only</span>
                <span className="text-xs text-muted-foreground">
                  Commits to the branch, no {reviewRequest}
                </span>
              </span>
            </DropdownMenuRadioItem>
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}

function PushButtonIcon({
  isPending,
  createPr,
}: {
  isPending: boolean
  createPr: boolean
}) {
  if (isPending) {
    return <Loader2Icon className="size-3.5 animate-spin" />
  }
  if (createPr) {
    return <GitPullRequestIcon className="size-3.5" />
  }
  return <ArrowUpIcon className="size-3.5" />
}

function getBlockedPushBranch({
  targetBranch,
  baseBranch,
  branches,
}: {
  targetBranch: string
  baseBranch: string | undefined
  branches: GitBranchInfo[] | undefined
}): string | undefined {
  if (!targetBranch) {
    return undefined
  }
  if (targetBranch === baseBranch) {
    return baseBranch
  }
  const isRepositoryDefault = branches?.some(
    (candidate) => candidate.is_default && candidate.name === targetBranch
  )
  return isRepositoryDefault ? targetBranch : undefined
}

function getPushButtonLabel({
  isPackage,
  isBlocked,
  isPending,
  createPr,
  targetBranch,
  reviewRequestShort,
}: {
  isPackage: boolean
  isBlocked: boolean
  isPending: boolean
  createPr: boolean
  targetBranch: string
  reviewRequestShort: string
}): string {
  if (isPending) {
    return isPackage ? "Publishing..." : "Pushing..."
  }
  if (isBlocked) {
    return "Pick another branch"
  }
  // Keep the label stable; the preview above already shows what changes.
  const push = isPackage ? "Publish package" : "Push"
  if (createPr) {
    return `${push} and open ${reviewRequestShort}`
  }
  return `${push} to ${targetBranch}`
}

function getPushConfirmation({
  isPackage,
  createPr,
  fileCount,
  targetBranch,
  baseBranch,
  reviewRequest,
  includeSchedules,
}: {
  isPackage: boolean
  createPr: boolean
  fileCount: number
  targetBranch: string
  baseBranch: string | undefined
  reviewRequest: string
  includeSchedules: boolean
}): string {
  const files = `${fileCount} changed ${fileCount === 1 ? "file" : "files"}`
  const subject = isPackage ? `the package (${files})` : files
  const commit = `This commits ${subject} to ${targetBranch}`
  const target = createPr
    ? `${commit} and opens a ${reviewRequest} into ${baseBranch ?? "the base branch"}.`
    : `${commit} without a ${reviewRequest}.`
  // Packages never carry schedules, so there is no choice to restate.
  if (isPackage) {
    return target
  }
  const schedules = includeSchedules
    ? "Workflow schedules are included."
    : "Workflow schedules are excluded."
  return `${target} ${schedules}`
}

function getPushToastTitle({
  isPackage,
  hasPr,
  targetBranch,
  reviewRequestShort,
}: {
  isPackage: boolean
  hasPr: boolean
  targetBranch: string
  reviewRequestShort: string
}): string {
  if (isPackage && hasPr) {
    return `Package ${reviewRequestShort} ready`
  }
  if (isPackage) {
    return `Package published to ${targetBranch}`
  }
  if (hasPr) {
    return `${reviewRequestShort} ready`
  }
  return `Pushed to ${targetBranch}`
}

function getPushPreviewSummary(
  diffs: PullResourceDiff[],
  compareRef: string | undefined
): string {
  const ref = compareRef ?? "the branch"
  const counts = formatChangeCounts(diffs)
  return counts
    ? `${counts}, compared with ${ref}`
    : `No changes compared with ${ref}`
}
