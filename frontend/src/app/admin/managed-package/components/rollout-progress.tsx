"use client"

import type { ManagedRolloutRead, ManagedTargetRead } from "@/client"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { APPLICABLE_ROLLOUT_STATUSES } from "../managed-package-utils"
import { RolloutStatusBadge } from "./status-badge"

/** Props for {@link RolloutProgress}. */
export interface RolloutProgressProps {
  rollouts: ManagedRolloutRead[]
  targetsById: Map<string, ManagedTargetRead>
  isActive: boolean
  applyPending: boolean
  onApply: (rolloutIds: string[]) => void
  onShowDetails: (rolloutId: string) => void
  onMatchReferences: (target: ManagedTargetRead) => void
  onDismiss: () => void
}

function summarize(rollout: ManagedRolloutRead): string {
  const preview = rollout.preview
  if (!preview) {
    return "-"
  }
  const parts = [`${preview.changes?.length ?? 0} changes`]
  const conflicts = preview.conflicts?.length ?? 0
  if (conflicts > 0) {
    parts.push(`${conflicts} conflicts`)
  }
  const references = preview.references?.length ?? 0
  if (references > 0) {
    parts.push(`${references} unresolved references`)
  }
  const deleteWarnings = preview.delete_warnings?.length ?? 0
  if (deleteWarnings > 0) {
    parts.push(`${deleteWarnings} delete warnings`)
  }
  return parts.join(", ")
}

/** Live status of the rollouts started from this page, with the apply step. */
export function RolloutProgress({
  rollouts,
  targetsById,
  isActive,
  applyPending,
  onApply,
  onShowDetails,
  onMatchReferences,
  onDismiss,
}: RolloutProgressProps) {
  const applicable = rollouts.filter((rollout) =>
    APPLICABLE_ROLLOUT_STATUSES.has(rollout.status)
  )

  return (
    <SettingsSection
      title="Rollouts"
      action={
        <div className="flex items-center gap-2">
          {/* Dismissing stops polling, so wait until every rollout settles
              and the targets table gets the final state. */}
          <Button
            size="sm"
            variant="ghost"
            onClick={onDismiss}
            disabled={isActive}
          >
            Dismiss
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => onApply(applicable.map((rollout) => rollout.id))}
            disabled={applicable.length === 0 || applyPending}
          >
            {applyPending
              ? "Applying..."
              : `Apply ready targets (${applicable.length})`}
          </Button>
        </div>
      }
    >
      <SettingsCard>
        {rollouts.map((rollout) => {
          const target = rollout.target_id
            ? targetsById.get(rollout.target_id)
            : undefined
          return (
            <RowMenuTarget key={rollout.id}>
              <div>
                <SettingsRow
                  label={
                    <span className="flex flex-wrap items-center gap-2">
                      {target?.workspace_name ?? rollout.workspace_id}
                      <RolloutStatusBadge status={rollout.status} />
                    </span>
                  }
                  description={
                    <>
                      <span className="block">
                        {target?.organization_name &&
                          `${target.organization_name} · `}
                        <code>{rollout.tag ?? "—"}</code>
                      </span>
                      {rollout.error ? (
                        <span className="text-destructive">
                          {rollout.error}
                        </span>
                      ) : (
                        summarize(rollout)
                      )}
                    </>
                  }
                >
                  <RowMenu>
                    <RowMenuButton />
                    <RowMenuContent>
                      {rollout.status === "needs_references" && target && (
                        <RowMenuItem onClick={() => onMatchReferences(target)}>
                          References
                        </RowMenuItem>
                      )}
                      <RowMenuItem onClick={() => onShowDetails(rollout.id)}>
                        Details
                      </RowMenuItem>
                    </RowMenuContent>
                  </RowMenu>
                </SettingsRow>
              </div>
            </RowMenuTarget>
          )
        })}
      </SettingsCard>
    </SettingsSection>
  )
}
