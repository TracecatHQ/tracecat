"use client"

import { MoreHorizontalIcon, PlusIcon } from "lucide-react"
import { useEffect, useState } from "react"
import type {
  GitTagInfo,
  ManagedRolloutRead,
  ManagedTargetRead,
} from "@/client"
import { ListEmptyState } from "@/components/list-empty-state"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  RowMenu,
  RowMenuContent,
  RowMenuItem,
  RowMenuSeparator,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { toast } from "@/components/ui/use-toast"
import { getApiErrorDetail } from "@/lib/errors"
import { getRelativeTime } from "@/lib/event-history"
import { toastApiError } from "../managed-package-utils"
import {
  useApplyRollouts,
  usePreviewRollouts,
  useResumableRollouts,
  useTrackedRollouts,
  useUnassignTarget,
} from "../use-managed-package"
import { AssignTargetDialog } from "./assign-target-dialog"
import { BumpControls } from "./bump-controls"
import { ChangePinDialog } from "./change-pin-dialog"
import { ReferenceMatchDialog } from "./reference-match-dialog"
import { RolloutDetailSheet } from "./rollout-detail-sheet"
import { RolloutProgress } from "./rollout-progress"
import { TargetStatusBadge } from "./status-badge"
import { UnassignTargetDialog } from "./unassign-target-dialog"

/** Props for {@link TargetsSection}. */
export interface TargetsSectionProps {
  targets: ManagedTargetRead[]
  tags: GitTagInfo[]
  isLoading: boolean
  error: unknown
  hasSource: boolean
}

/**
 * Target workspaces, with the version bump flow: select targets, pick a tag,
 * preview, review each target, then apply the ready ones.
 */
export function TargetsSection({
  targets,
  tags,
  isLoading,
  error,
  hasSource,
}: TargetsSectionProps) {
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [assignOpen, setAssignOpen] = useState(false)
  const [pinTarget, setPinTarget] = useState<ManagedTargetRead | null>(null)
  const [referencesTarget, setReferencesTarget] =
    useState<ManagedTargetRead | null>(null)
  const [unassign, setUnassign] = useState<{
    rolloutId: string
    target: ManagedTargetRead
  } | null>(null)
  // Snapshots of the rollouts started here; live data comes from polling.
  const [tracked, setTracked] = useState<ManagedRolloutRead[]>([])
  const [detailRolloutId, setDetailRolloutId] = useState<string | null>(null)

  // Pick up rollouts started on an earlier visit, once, without replacing
  // any started here since.
  const { rollouts: resumable } = useResumableRollouts()
  const [resumed, setResumed] = useState(false)
  useEffect(() => {
    if (resumed || !resumable) {
      return
    }
    setResumed(true)
    setTracked((current) => [
      ...resumable.filter(
        (rollout) =>
          !current.some((started) => started.target_id === rollout.target_id)
      ),
      ...current,
    ])
  }, [resumable, resumed])

  const previewRollouts = usePreviewRollouts()
  const applyRollouts = useApplyRollouts()
  const unassignTarget = useUnassignTarget()
  const live = useTrackedRollouts(tracked.map((rollout) => rollout.id))

  const liveById = new Map(
    live.rollouts.map((rollout) => [rollout.id, rollout])
  )
  const rollouts = tracked.map((rollout) => liveById.get(rollout.id) ?? rollout)
  const targetsById = new Map(targets.map((target) => [target.id, target]))
  const selectedTargets = targets.filter((target) => selectedIds.has(target.id))
  const detailRollout =
    rollouts.find((rollout) => rollout.id === detailRolloutId) ?? null

  const allSelected =
    targets.length > 0 && selectedTargets.length === targets.length
  let headerChecked: boolean | "indeterminate" = false
  if (allSelected) {
    headerChecked = true
  } else if (selectedTargets.length > 0) {
    headerChecked = "indeterminate"
  }

  function toggleTarget(targetId: string, checked: boolean) {
    setSelectedIds((current) => {
      const next = new Set(current)
      if (checked) {
        next.add(targetId)
      } else {
        next.delete(targetId)
      }
      return next
    })
  }

  async function startPreview(targetIds: string[], tag: string | null) {
    try {
      const created = await previewRollouts.mutateAsync({ targetIds, tag })
      // A new preview supersedes the target's earlier one, so replace it.
      setTracked((current) => [
        ...current.filter(
          (rollout) => !targetIds.includes(rollout.target_id ?? "")
        ),
        ...created,
      ])
    } catch (err) {
      toastApiError("Failed to start preview", err)
    }
  }

  async function handleApply(rolloutIds: string[]) {
    try {
      const result = await applyRollouts.mutateAsync(rolloutIds)
      const started = result.filter(
        (rollout) => rollout.status === "applying"
      ).length
      toast({
        title: "Apply started",
        description: `Applying ${started} target${started === 1 ? "" : "s"}.`,
      })
      await live.refetch()
    } catch (err) {
      toastApiError("Failed to apply rollouts", err)
    }
  }

  async function handleUnassign(target: ManagedTargetRead) {
    try {
      const rollout = await unassignTarget.mutateAsync(target.id)
      setUnassign({ rolloutId: rollout.id, target })
    } catch (err) {
      toastApiError("Failed to start unassign preview", err)
    }
  }

  return (
    <>
      <SettingsSection
        title="Targets"
        action={
          <Button
            size="sm"
            variant="outline"
            onClick={() => setAssignOpen(true)}
            disabled={!hasSource || tags.length === 0}
          >
            <PlusIcon className="mr-1 size-3" />
            Assign target
          </Button>
        }
      >
        {selectedTargets.length > 0 && (
          <BumpControls
            selectedTargets={selectedTargets}
            tags={tags}
            isPending={previewRollouts.isPending}
            onPreview={(tag) =>
              startPreview(
                selectedTargets.map((target) => target.id),
                tag
              )
            }
            onClearSelection={() => setSelectedIds(new Set())}
          />
        )}

        <SettingsCard>
          {isLoading && <SettingsRow label="Loading targets..." />}
          {!isLoading && Boolean(error) && (
            <SettingsRow
              label={
                <span role="alert" className="text-destructive">
                  {getApiErrorDetail(error) ?? "Failed to load targets."}
                </span>
              }
            />
          )}
          {!isLoading && !error && targets.length === 0 && (
            <ListEmptyState
              className="!min-h-40"
              title="No targets"
              description="Assign a workspace to deploy the package to it."
            />
          )}
          {!isLoading && !error && targets.length > 0 && (
            <>
              <SettingsRow
                label={
                  <label htmlFor="select-all-targets">Select all targets</label>
                }
              >
                <Checkbox
                  id="select-all-targets"
                  aria-label="Select all targets"
                  checked={headerChecked}
                  onCheckedChange={(value) =>
                    setSelectedIds(
                      value === true
                        ? new Set(targets.map((target) => target.id))
                        : new Set()
                    )
                  }
                />
              </SettingsRow>
              {targets.map((target) => (
                <RowMenuTarget key={target.id}>
                  <div>
                    <SettingsRow
                      label={
                        <div className="flex items-center gap-2">
                          <Checkbox
                            aria-label={`Select ${target.workspace_name}`}
                            checked={selectedIds.has(target.id)}
                            onCheckedChange={(value) =>
                              toggleTarget(target.id, value === true)
                            }
                          />
                          <span className="truncate">
                            {target.workspace_name}
                          </span>
                          <TargetStatusBadge
                            status={target.last_rollout_status}
                          />
                        </div>
                      }
                      description={
                        <span className="block pl-6">
                          {target.organization_name} · Pinned:{" "}
                          <code>{target.pinned_tag}</code> · Applied:{" "}
                          <code>{target.last_applied_tag ?? "—"}</code>
                          {target.last_rollout_at &&
                            ` · Last rollout: ${getRelativeTime(new Date(target.last_rollout_at))}`}
                        </span>
                      }
                    >
                      <RowMenu>
                        <DropdownMenuTrigger asChild>
                          <Button
                            variant="ghost"
                            size="icon"
                            className="size-8"
                            aria-label={`Actions for ${target.workspace_name}`}
                          >
                            <MoreHorizontalIcon className="size-4" />
                          </Button>
                        </DropdownMenuTrigger>
                        <RowMenuContent align="end">
                          <RowMenuItem onSelect={() => setPinTarget(target)}>
                            Change pin
                          </RowMenuItem>
                          <RowMenuItem
                            onSelect={() => setReferencesTarget(target)}
                          >
                            References
                          </RowMenuItem>
                          <RowMenuSeparator />
                          <RowMenuItem
                            className="text-destructive focus:text-destructive"
                            disabled={unassignTarget.isPending}
                            onSelect={() => handleUnassign(target)}
                          >
                            Unassign
                          </RowMenuItem>
                        </RowMenuContent>
                      </RowMenu>
                    </SettingsRow>
                  </div>
                </RowMenuTarget>
              ))}
            </>
          )}
        </SettingsCard>
      </SettingsSection>

      {rollouts.length > 0 && (
        <RolloutProgress
          rollouts={rollouts}
          targetsById={targetsById}
          isActive={live.isActive}
          applyPending={applyRollouts.isPending}
          onApply={handleApply}
          onShowDetails={setDetailRolloutId}
          onMatchReferences={setReferencesTarget}
          onDismiss={() => setTracked([])}
        />
      )}

      <AssignTargetDialog
        open={assignOpen}
        onOpenChange={setAssignOpen}
        tags={tags}
      />
      <ChangePinDialog
        target={pinTarget}
        tags={tags}
        onOpenChange={(open) => {
          if (!open) setPinTarget(null)
        }}
      />
      <ReferenceMatchDialog
        target={referencesTarget}
        onOpenChange={(open) => {
          if (!open) setReferencesTarget(null)
        }}
        onPreviewAgain={(target, tag) => startPreview([target.id], tag)}
      />
      <UnassignTargetDialog
        rolloutId={unassign?.rolloutId ?? null}
        target={unassign?.target ?? null}
        onOpenChange={(open) => {
          if (!open) setUnassign(null)
        }}
      />
      <RolloutDetailSheet
        rollout={detailRollout}
        target={
          detailRollout?.target_id
            ? (targetsById.get(detailRollout.target_id) ?? null)
            : null
        }
        onOpenChange={(open) => {
          if (!open) setDetailRolloutId(null)
        }}
      />
    </>
  )
}
