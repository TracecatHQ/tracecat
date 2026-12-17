"use client"

import {
  Check,
  CircleDashedIcon,
  CircleIcon,
  CircleSlashIcon,
  Copy,
  ExternalLink,
  ListIcon,
  ListTreeIcon,
  PanelRight,
  ScaleIcon,
  ShieldAlertIcon,
  SignalHighIcon,
  SignalIcon,
  TagsIcon,
  Trash2,
  UserIcon,
} from "lucide-react"
import Link from "next/link"
import {
  type MouseEvent,
  type ReactNode,
  useEffect,
  useMemo,
  useState,
} from "react"
import type {
  CaseDropdownDefinitionRead,
  CaseDurationDefinitionRead,
  CaseFieldReadMinimal,
  CaseListLayout,
  CasePriority,
  CaseReadMinimal,
  CaseSeverity,
  CaseStatus,
  CaseTagRead,
  CaseUpdate,
  CaseVerdict,
  WorkspaceMember,
} from "@/client"
import {
  casesAddTag,
  casesRemoveTag,
  casesSetCaseDropdownValue,
  casesUpdateCase,
} from "@/client"
import {
  CaseBadge,
  CaseColumnBadge,
  tintColor,
} from "@/components/cases/case-badge"
import {
  getCategoryTextClass,
  PRIORITIES,
  SEVERITIES,
  STATUSES,
  VERDICTS,
} from "@/components/cases/case-categories"
import { CaseUserAvatar } from "@/components/cases/case-panel-common"
import { NO_VERDICT, UNASSIGNED } from "@/components/cases/case-panel-selectors"
import { DynamicLucideIcon } from "@/components/dynamic-lucide-icon"
import {
  CreatedAtTimestamp,
  RowTimestamps,
  UpdatedAtTimestamp,
} from "@/components/timestamps"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import {
  ContextMenu,
  ContextMenuCheckboxItem,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuRadioGroup,
  ContextMenuRadioItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { User } from "@/lib/auth"
import { formatCaseFieldDisplayLabel } from "@/lib/case-field-display"
import { parseDurationColumnId } from "@/lib/cases/duration-columns"
import { invalidateAfterCaseUpdate } from "@/lib/cases/invalidation"
import { caseHref } from "@/lib/cases/urls"
import { useQueryClient } from "@/lib/query"
import { durationToHumanReadable, formatISODurationCompact } from "@/lib/time"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

function ColumnCell({ children }: { children?: ReactNode }) {
  return (
    <div className="flex min-w-0 items-center overflow-hidden pr-3">
      {children}
    </div>
  )
}

function withBadgeTooltip(
  badge: ReactNode,
  tooltip: ReactNode,
  key: string
): ReactNode {
  if (!tooltip) {
    return badge
  }

  return (
    <Tooltip key={key}>
      <TooltipTrigger asChild>{badge}</TooltipTrigger>
      <TooltipContent side="top" className="px-2 py-1 text-xs">
        {tooltip}
      </TooltipContent>
    </Tooltip>
  )
}

function formatTooltipTimestamp(timestamp?: string | null): string | null {
  if (!timestamp) {
    return null
  }

  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) {
    return null
  }

  return date.toLocaleString()
}

function buildDurationTooltipContent(
  name: string,
  duration: string,
  startedAt?: string | null,
  endedAt?: string | null
): ReactNode {
  const startedLabel = formatTooltipTimestamp(startedAt)
  const endedLabel = formatTooltipTimestamp(endedAt)

  return (
    <div className="space-y-1">
      <div className="font-medium">{name}</div>
      <div>Duration: {durationToHumanReadable(duration)}</div>
      {startedLabel && <div>Started: {startedLabel}</div>}
      {endedLabel && <div>Ended: {endedLabel}</div>}
    </div>
  )
}

interface CaseItemProps {
  caseData: CaseReadMinimal
  isSelected: boolean
  isChecked?: boolean
  onCheckChange?: (checked: boolean) => void
  onClick: () => void
  onDeleteRequest?: (caseData: CaseReadMinimal) => void
  /** Adds an "Open in side panel" context menu item when set. */
  onOpenInSidePanel?: (caseData: CaseReadMinimal) => void
  tags?: CaseTagRead[]
  members?: WorkspaceMember[]
  dropdownDefinitions?: CaseDropdownDefinitionRead[]
  fieldMetadataById?: ReadonlyMap<
    string,
    Pick<CaseFieldReadMinimal, "display_name" | "type">
  >
  durationNamesById?: ReadonlyMap<CaseDurationDefinitionRead["id"], string>
  visibleColumnIds?: string[]
  /** Shows the hover checkbox for bulk selection. */
  selectable?: boolean
  /** "columns" renders one cell per table column instead of a single row. */
  layout?: CaseListLayout
  /** CSS grid columns shared with the table header in the columns layout. */
  gridTemplateColumns?: string
}

export function CaseItem({
  caseData,
  isSelected,
  isChecked = false,
  onCheckChange,
  onClick,
  onDeleteRequest,
  onOpenInSidePanel,
  tags,
  members,
  dropdownDefinitions,
  fieldMetadataById,
  durationNamesById,
  visibleColumnIds,
  selectable = true,
  layout = "minimal",
  gridTemplateColumns,
}: CaseItemProps) {
  const isColumns = layout === "columns"
  const workspaceId = useWorkspaceId()
  const href = caseHref(workspaceId, caseData.id)
  const handleLinkClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey ||
      event.button !== 0
    ) {
      return
    }
    onClick?.()
  }
  const queryClient = useQueryClient()
  // Refetch the list and, if this case is open in a panel, the case itself
  // with its events and durations. Closing or resolving it can also close its
  // sub-cases, so then every open case and all case events are refetched.
  const refreshCaseQueries = async (update: Pick<CaseUpdate, "status"> = {}) =>
    await invalidateAfterCaseUpdate(
      queryClient,
      caseData.id,
      workspaceId,
      update
    )
  const priorityConfig = PRIORITIES[caseData.priority]
  const severityConfig = SEVERITIES[caseData.severity]
  const verdictConfig = caseData.verdict ? VERDICTS[caseData.verdict] : null
  const statusConfig = STATUSES[caseData.status]

  // Track context menu open state for highlighting
  const [isContextMenuOpen, setIsContextMenuOpen] = useState(false)

  // Track optimistic tag state
  const [optimisticTags, setOptimisticTags] = useState<Set<string> | null>(null)

  // Reset optimistic state when server data changes
  useEffect(() => {
    setOptimisticTags(null)
  }, [caseData.tags])

  const columnBadgesById = useMemo(() => {
    const badges = new Map<string, ReactNode>()
    for (const columnId of visibleColumnIds ?? []) {
      const defId = parseDurationColumnId(columnId)
      if (columnId.startsWith("dropdown:")) {
        const ref = columnId.slice("dropdown:".length)
        const dv = caseData.dropdown_values?.find(
          (v) => v.definition_ref === ref
        )
        if (dv?.option_label) {
          const badge = (
            <CaseColumnBadge
              key={columnId}
              label={dv.option_label}
              iconName={dv.option_icon_name}
              color={dv.option_color}
              className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
            />
          )
          badges.set(
            columnId,
            withBadgeTooltip(
              badge,
              dv.definition_name || dv.definition_ref || ref,
              columnId
            )
          )
        }
      } else if (columnId.startsWith("field:")) {
        const fieldId = columnId.slice("field:".length)
        const value = caseData.field_values?.[fieldId]
        if (value != null) {
          const fieldMetadata = fieldMetadataById?.get(fieldId)
          const label = formatCaseFieldDisplayLabel(value, fieldMetadata?.type)
          const badge = (
            <CaseColumnBadge
              key={columnId}
              label={label}
              className="h-5 min-w-0 max-w-full shrink-0 px-1.5 py-0 text-[10px]"
            />
          )
          badges.set(
            columnId,
            withBadgeTooltip(
              badge,
              fieldMetadata?.display_name ?? fieldId,
              columnId
            )
          )
        }
      } else if (defId !== null) {
        const dur = caseData.durations?.find((d) => d.definition_id === defId)
        if (dur?.duration == null) {
          continue
        }
        const formattedValue = formatISODurationCompact(dur.duration, {
          maxUnits: 1,
        })
        if (!formattedValue) {
          continue
        }
        const durationName = durationNamesById?.get(defId) ?? "Duration"
        const tooltipContent = buildDurationTooltipContent(
          durationName,
          dur.duration,
          dur.started_at,
          dur.ended_at
        )
        // The columns layout names the duration in its header.
        const badge = (
          <CaseColumnBadge
            key={columnId}
            iconName="timer"
            className="h-5 max-w-[172px] shrink-0 px-1.5 py-0 text-[10px]"
            content={
              isColumns ? (
                <span className="truncate">{formattedValue}</span>
              ) : (
                <span className="flex min-w-0 items-center gap-0.5">
                  <span className="truncate">{durationName}</span>
                  <span className="shrink-0">: {formattedValue}</span>
                </span>
              )
            }
          />
        )
        badges.set(columnId, withBadgeTooltip(badge, tooltipContent, columnId))
      }
    }
    return badges
  }, [
    visibleColumnIds,
    fieldMetadataById,
    durationNamesById,
    isColumns,
    caseData.dropdown_values,
    caseData.field_values,
    caseData.durations,
  ])

  const summaryColumnBadges = useMemo(() => {
    const badges = [...columnBadgesById]
      .filter(([columnId]) => parseDurationColumnId(columnId) === null)
      .map(([, badge]) => badge)
    return badges.length > 0 ? badges : null
  }, [columnBadgesById])

  const durationBadges = useMemo(() => {
    const badges = [...columnBadgesById]
      .filter(([columnId]) => parseDurationColumnId(columnId) !== null)
      .map(([, badge]) => badge)
    return badges.length > 0 ? badges : null
  }, [columnBadgesById])

  const handleCheckboxClick = (e: React.MouseEvent) => {
    e.stopPropagation()
    onCheckChange?.(!isChecked)
  }

  const handleCopyId = async () => {
    try {
      await navigator.clipboard.writeText(caseData.id)
      toast({
        title: "Case ID copied",
        description: (
          <div className="flex flex-col space-y-2">
            <span>
              Case ID copied for{" "}
              <b className="inline-block">{caseData.short_id}</b>
            </span>
            <span className="text-muted-foreground">ID: {caseData.id}</span>
          </div>
        ),
      })
    } catch (error) {
      console.error("Failed to copy to clipboard:", error)
      toast({
        title: "Failed to copy",
        description: "Could not copy case ID to clipboard",
        variant: "destructive",
      })
    }
  }

  const handleTagToggle = async (tagId: string, hasTag: boolean) => {
    // Optimistically update the UI immediately
    const currentTags =
      optimisticTags ?? new Set(caseData.tags?.map((t) => t.id) ?? [])
    const newTags = new Set(currentTags)
    if (hasTag) {
      newTags.delete(tagId)
    } else {
      newTags.add(tagId)
    }
    setOptimisticTags(newTags)

    try {
      if (hasTag) {
        await casesRemoveTag({
          caseId: caseData.id,
          tagIdentifier: tagId,
          workspaceId,
        })
        const tag = tags?.find((t) => t.id === tagId)
        toast({
          title: "Tag removed",
          description: `Successfully removed tag "${tag?.name}" from case`,
        })
      } else {
        await casesAddTag({
          caseId: caseData.id,
          workspaceId,
          requestBody: {
            tag_id: tagId,
          },
        })
        const tag = tags?.find((t) => t.id === tagId)
        toast({
          title: "Tag added",
          description: `Successfully added tag "${tag?.name}" to case`,
        })
      }
      // Invalidate to refetch - optimistic state will be reset by useEffect when new data arrives
      await refreshCaseQueries()
    } catch (error) {
      // Revert optimistic update on error
      setOptimisticTags(null)
      console.error("Failed to modify tag:", error)
      toast({
        title: "Error",
        description: `Failed to ${hasTag ? "remove" : "add"} tag ${hasTag ? "from" : "to"} case`,
        variant: "destructive",
      })
    }
  }

  const handleStatusChange = async (status: CaseStatus) => {
    if (status === caseData.status) return
    try {
      await casesUpdateCase({
        workspaceId,
        caseId: caseData.id,
        requestBody: { status },
      })
      toast({
        title: "Status updated",
        description: `Case status changed to ${STATUSES[status].label}`,
      })
      await refreshCaseQueries({ status })
    } catch (error) {
      console.error("Failed to update status:", error)
      toast({
        title: "Error",
        description: "Failed to update case status",
        variant: "destructive",
      })
    }
  }

  const handlePriorityChange = async (priority: CasePriority) => {
    if (priority === caseData.priority) return
    try {
      await casesUpdateCase({
        workspaceId,
        caseId: caseData.id,
        requestBody: { priority },
      })
      toast({
        title: "Priority updated",
        description: `Case priority changed to ${PRIORITIES[priority].label}`,
      })
      await refreshCaseQueries()
    } catch (error) {
      console.error("Failed to update priority:", error)
      toast({
        title: "Error",
        description: "Failed to update case priority",
        variant: "destructive",
      })
    }
  }

  const handleSeverityChange = async (severity: CaseSeverity) => {
    if (severity === caseData.severity) return
    try {
      await casesUpdateCase({
        workspaceId,
        caseId: caseData.id,
        requestBody: { severity },
      })
      toast({
        title: "Severity updated",
        description: `Case severity changed to ${SEVERITIES[severity].label}`,
      })
      await refreshCaseQueries()
    } catch (error) {
      console.error("Failed to update severity:", error)
      toast({
        title: "Error",
        description: "Failed to update case severity",
        variant: "destructive",
      })
    }
  }

  const handleVerdictChange = async (verdict: CaseVerdict | null) => {
    if (verdict === (caseData.verdict ?? null)) return
    try {
      await casesUpdateCase({
        workspaceId,
        caseId: caseData.id,
        requestBody: { verdict },
      })
      toast({
        title: "Verdict updated",
        description: verdict
          ? `Case verdict changed to ${VERDICTS[verdict].label}`
          : "Case verdict cleared",
      })
      await refreshCaseQueries()
    } catch (error) {
      console.error("Failed to update verdict:", error)
      toast({
        title: "Error",
        description: "Failed to update case verdict",
        variant: "destructive",
      })
    }
  }

  const handleAssigneeChange = async (assigneeId: string) => {
    const newAssigneeId = assigneeId === UNASSIGNED ? null : assigneeId
    const currentAssigneeId = caseData.assignee?.id ?? null
    if (newAssigneeId === currentAssigneeId) return
    try {
      await casesUpdateCase({
        workspaceId,
        caseId: caseData.id,
        requestBody: { assignee_id: newAssigneeId },
      })
      const assigneeName = newAssigneeId
        ? (members?.find((m) => m.user_id === newAssigneeId)?.email ?? "user")
        : "unassigned"
      toast({
        title: "Assignee updated",
        description: newAssigneeId
          ? `Case assigned to ${assigneeName}`
          : "Case unassigned",
      })
      await refreshCaseQueries()
    } catch (error) {
      console.error("Failed to update assignee:", error)
      toast({
        title: "Error",
        description: "Failed to update case assignee",
        variant: "destructive",
      })
    }
  }

  const handleDropdownChange = async (
    definitionId: string,
    optionId: string | null
  ) => {
    try {
      await casesSetCaseDropdownValue({
        workspaceId,
        caseId: caseData.id,
        definitionId,
        requestBody: { option_id: optionId },
      })
      toast({
        title: "Dropdown updated",
        description: optionId
          ? "Dropdown value updated"
          : "Dropdown value cleared",
      })
      await refreshCaseQueries()
    } catch (error) {
      console.error("Failed to update dropdown:", error)
      toast({
        title: "Error",
        description: "Failed to update dropdown value",
        variant: "destructive",
      })
    }
  }

  // Compute effective tag state (optimistic or actual)
  const effectiveTagIds =
    optimisticTags ?? new Set(caseData.tags?.map((t) => t.id) ?? [])

  const rowClassName = cn(
    "group/item transition-colors hover:bg-muted/50",
    isSelected && "bg-muted",
    isChecked && "bg-muted/30",
    // Highlight when context menu is open
    isContextMenuOpen && "bg-muted/70"
  )

  // Checkbox - flat design, hidden by default, shown on hover or when checked
  const checkbox = selectable ? (
    <button
      type="button"
      className="flex h-7 w-7 shrink-0 items-center justify-center"
      onClick={handleCheckboxClick}
      role="checkbox"
      aria-checked={isChecked}
      aria-label={`Select case ${caseData.short_id}`}
    >
      <span
        className={cn(
          "flex size-4 shrink-0 items-center justify-center rounded-sm border transition-colors",
          // Hidden by default, visible on hover or when checked
          !isChecked && "opacity-0 group-hover/item:opacity-100",
          // Flat design - no shadows
          isChecked
            ? "border-primary bg-primary text-primary-foreground"
            : "border-muted-foreground/40 bg-transparent"
        )}
      >
        {isChecked && <Check className="size-3" aria-hidden />}
      </span>
    </button>
  ) : null

  const parentIndicators = (
    <>
      {caseData.parent && (
        <span
          className="shrink-0 text-[10px] text-muted-foreground"
          title={`Sub-case of ${caseData.parent.short_id}: ${caseData.parent.summary}`}
        >
          ↳ {caseData.parent.short_id}
        </span>
      )}
      {caseData.num_sub_cases > 0 && (
        <span
          className="inline-flex h-5 shrink-0 items-center gap-1 rounded-full bg-muted px-1.5 text-[10px] text-muted-foreground"
          title={`${caseData.num_sub_cases} sub-case${caseData.num_sub_cases === 1 ? "" : "s"}`}
        >
          <ListTreeIcon className="size-3" aria-hidden />
          {caseData.num_sub_cases}
        </span>
      )}
    </>
  )

  const searchMatch = caseData.search_match ? (
    <div className="mt-1 truncate text-[11px] text-muted-foreground">
      <span className="font-medium">
        Matched {caseData.search_match.matched_columns?.join(", ")}
      </span>
      {(caseData.search_match.excerpts?.length ?? 0) > 0 && (
        <span> · {caseData.search_match.excerpts?.join(" · ")}</span>
      )}
    </div>
  ) : null

  const assignee = caseData.assignee ? (
    <div className="flex shrink-0 items-center gap-1">
      <CaseUserAvatar user={new User(caseData.assignee)} size="sm" />
      <span className="max-w-[80px] truncate text-xs text-muted-foreground">
        {caseData.assignee.first_name?.split(/\s/)[0] ||
          caseData.assignee.email.split("@")[0]}
      </span>
    </div>
  ) : null

  const tagList =
    caseData.tags && caseData.tags.length > 0 ? (
      <div className="flex shrink-0 items-center gap-1">
        {caseData.tags.slice(0, 3).map((tag) => (
          <span
            key={tag.id}
            className={cn(
              "inline-flex h-5 items-center rounded-full px-2 text-[10px] font-medium",
              !tag.color && "bg-muted text-muted-foreground"
            )}
            style={
              tag.color
                ? {
                    backgroundColor: tintColor(tag.color),
                    color: tag.color,
                  }
                : undefined
            }
          >
            {tag.name}
          </span>
        ))}
        {caseData.tags.length > 3 && (
          <span className="text-[10px] text-muted-foreground">
            +{caseData.tags.length - 3}
          </span>
        )}
      </div>
    ) : null

  const contextMenuContent = (
    <ContextMenuContent className="w-48">
      <ContextMenuItem asChild className="text-xs">
        <Link
          href={caseHref(workspaceId, caseData.id)}
          target="_blank"
          rel="noopener noreferrer"
        >
          <ExternalLink className="mr-2 size-3.5" />
          Open in new tab
        </Link>
      </ContextMenuItem>

      {onOpenInSidePanel && (
        <ContextMenuItem
          className="text-xs"
          onClick={() => onOpenInSidePanel(caseData)}
        >
          <PanelRight className="mr-2 size-3.5" />
          Open in side panel
        </ContextMenuItem>
      )}

      <ContextMenuItem className="text-xs" onClick={handleCopyId}>
        <Copy className="mr-2 size-3.5" />
        Copy case ID
      </ContextMenuItem>

      <ContextMenuSeparator />

      {/* Status submenu */}
      <ContextMenuSub>
        <ContextMenuSubTrigger className="text-xs">
          <SignalIcon className="mr-2 size-3.5" />
          Status
        </ContextMenuSubTrigger>
        <ContextMenuSubContent className="w-40">
          <ContextMenuRadioGroup value={caseData.status}>
            {Object.values(STATUSES).map((status) => {
              const StatusIcon = status.icon
              return (
                <ContextMenuRadioItem
                  key={status.value}
                  value={status.value}
                  className="text-xs"
                  onClick={() => handleStatusChange(status.value)}
                >
                  <StatusIcon
                    className={cn(
                      "mr-2 size-3.5",
                      getCategoryTextClass(status.color)
                    )}
                  />
                  {status.label}
                </ContextMenuRadioItem>
              )
            })}
          </ContextMenuRadioGroup>
        </ContextMenuSubContent>
      </ContextMenuSub>

      {/* Priority submenu */}
      <ContextMenuSub>
        <ContextMenuSubTrigger className="text-xs">
          <SignalHighIcon className="mr-2 size-3.5" />
          Priority
        </ContextMenuSubTrigger>
        <ContextMenuSubContent className="w-40">
          <ContextMenuRadioGroup value={caseData.priority}>
            {Object.values(PRIORITIES).map((priority) => {
              const PriorityIcon = priority.icon
              return (
                <ContextMenuRadioItem
                  key={priority.value}
                  value={priority.value}
                  className="text-xs"
                  onClick={() => handlePriorityChange(priority.value)}
                >
                  <PriorityIcon
                    className={cn(
                      "mr-2 size-3.5",
                      getCategoryTextClass(priority.color)
                    )}
                  />
                  {priority.label}
                </ContextMenuRadioItem>
              )
            })}
          </ContextMenuRadioGroup>
        </ContextMenuSubContent>
      </ContextMenuSub>

      {/* Severity submenu */}
      <ContextMenuSub>
        <ContextMenuSubTrigger className="text-xs">
          <ShieldAlertIcon className="mr-2 size-3.5" />
          Severity
        </ContextMenuSubTrigger>
        <ContextMenuSubContent className="w-40">
          <ContextMenuRadioGroup value={caseData.severity}>
            {Object.values(SEVERITIES).map((severity) => {
              const SeverityIcon = severity.icon
              return (
                <ContextMenuRadioItem
                  key={severity.value}
                  value={severity.value}
                  className="text-xs"
                  onClick={() => handleSeverityChange(severity.value)}
                >
                  <SeverityIcon
                    className={cn(
                      "mr-2 size-3.5",
                      getCategoryTextClass(severity.color)
                    )}
                  />
                  {severity.label}
                </ContextMenuRadioItem>
              )
            })}
          </ContextMenuRadioGroup>
        </ContextMenuSubContent>
      </ContextMenuSub>

      {/* Verdict submenu */}
      <ContextMenuSub>
        <ContextMenuSubTrigger className="text-xs">
          <ScaleIcon className="mr-2 size-3.5" />
          Verdict
        </ContextMenuSubTrigger>
        <ContextMenuSubContent className="w-40">
          <ContextMenuRadioGroup value={caseData.verdict ?? NO_VERDICT}>
            <ContextMenuRadioItem
              value={NO_VERDICT}
              className="text-xs"
              onClick={() => handleVerdictChange(null)}
            >
              <CircleDashedIcon className="mr-2 size-3.5 text-muted-foreground" />
              No verdict
            </ContextMenuRadioItem>
            {Object.values(VERDICTS).map((verdict) => {
              const VerdictIcon = verdict.icon
              return (
                <ContextMenuRadioItem
                  key={verdict.value}
                  value={verdict.value}
                  className="text-xs"
                  onClick={() => handleVerdictChange(verdict.value)}
                >
                  <VerdictIcon
                    className={cn(
                      "mr-2 size-3.5",
                      getCategoryTextClass(verdict.color)
                    )}
                  />
                  {verdict.label}
                </ContextMenuRadioItem>
              )
            })}
          </ContextMenuRadioGroup>
        </ContextMenuSubContent>
      </ContextMenuSub>

      {/* Assignee submenu */}
      <ContextMenuSub>
        <ContextMenuSubTrigger className="text-xs">
          <UserIcon className="mr-2 size-3.5" />
          Assignee
        </ContextMenuSubTrigger>
        <ContextMenuSubContent className="w-56">
          <ContextMenuRadioGroup value={caseData.assignee?.id ?? UNASSIGNED}>
            <ContextMenuRadioItem
              value={UNASSIGNED}
              className="text-xs"
              onClick={() => handleAssigneeChange(UNASSIGNED)}
            >
              <CircleSlashIcon className="mr-2 size-3 text-muted-foreground/50" />
              Unassigned
            </ContextMenuRadioItem>
            {members?.map((member) => {
              const initials = member.email[0].toUpperCase()
              return (
                <ContextMenuRadioItem
                  key={member.user_id}
                  value={member.user_id}
                  className="text-xs"
                  onClick={() => handleAssigneeChange(member.user_id)}
                >
                  <Avatar className="mr-2 size-4">
                    <AvatarFallback className="text-[8px] font-medium">
                      {initials}
                    </AvatarFallback>
                  </Avatar>
                  <span className="truncate">{member.email}</span>
                </ContextMenuRadioItem>
              )
            })}
          </ContextMenuRadioGroup>
        </ContextMenuSubContent>
      </ContextMenuSub>

      {/* Tags submenu */}
      {tags && tags.length > 0 ? (
        <ContextMenuSub>
          <ContextMenuSubTrigger className="text-xs">
            <TagsIcon className="mr-2 size-3.5" />
            Tags
          </ContextMenuSubTrigger>
          <ContextMenuSubContent className="w-48">
            {tags.map((tag) => {
              const hasTag = effectiveTagIds.has(tag.id)
              return (
                <ContextMenuCheckboxItem
                  key={tag.id}
                  className="text-xs"
                  checked={hasTag}
                  onClick={async (e) => {
                    e.preventDefault()
                    await handleTagToggle(tag.id, hasTag)
                  }}
                >
                  <div
                    className={cn(
                      "mr-2 flex size-2 shrink-0 rounded-full",
                      !tag.color && "border border-muted-foreground/50 bg-muted"
                    )}
                    style={{
                      backgroundColor: tag.color || undefined,
                    }}
                  />
                  <span>{tag.name}</span>
                </ContextMenuCheckboxItem>
              )
            })}
          </ContextMenuSubContent>
        </ContextMenuSub>
      ) : (
        <ContextMenuItem
          className="!bg-transparent text-xs !text-muted-foreground hover:cursor-not-allowed"
          disabled
        >
          <TagsIcon className="mr-2 size-3.5" />
          <span>No tags available</span>
        </ContextMenuItem>
      )}

      {/* Dropdown submenus */}
      {dropdownDefinitions?.map((definition) => {
        const NONE_VALUE = "__NONE__"
        const currentValue = caseData.dropdown_values?.find(
          (dv) => dv.definition_id === definition.id
        )
        const currentOptionId = currentValue?.option_id ?? NONE_VALUE
        return (
          <ContextMenuSub key={definition.id}>
            <ContextMenuSubTrigger className="text-xs">
              {definition.icon_name ? (
                <DynamicLucideIcon
                  name={definition.icon_name}
                  className="mr-2 size-3.5"
                  fallback={<ListIcon className="mr-2 size-3.5" />}
                />
              ) : (
                <ListIcon className="mr-2 size-3.5" />
              )}
              {definition.name}
            </ContextMenuSubTrigger>
            <ContextMenuSubContent className="w-48">
              <ContextMenuRadioGroup value={currentOptionId}>
                <ContextMenuRadioItem
                  value={NONE_VALUE}
                  className="text-xs"
                  onClick={() => handleDropdownChange(definition.id, null)}
                >
                  <CircleIcon className="mr-2 size-3.5 text-muted-foreground" />
                  None
                </ContextMenuRadioItem>
                {definition.options?.map((opt) => {
                  const optionStyle = opt.color
                    ? ({ color: opt.color } as React.CSSProperties)
                    : undefined
                  return (
                    <ContextMenuRadioItem
                      key={opt.id}
                      value={opt.id}
                      className="text-xs"
                      onClick={() =>
                        handleDropdownChange(definition.id, opt.id)
                      }
                    >
                      {opt.icon_name ? (
                        <DynamicLucideIcon
                          name={opt.icon_name}
                          className="mr-2 size-3.5"
                          style={optionStyle}
                          fallback={
                            <CircleIcon
                              className="mr-2 size-3.5 text-muted-foreground"
                              style={optionStyle}
                            />
                          }
                        />
                      ) : opt.color ? (
                        <CircleIcon
                          className="mr-2 size-3.5"
                          style={optionStyle}
                        />
                      ) : (
                        <CircleIcon className="mr-2 size-3.5 text-muted-foreground" />
                      )}
                      <span style={optionStyle}>{opt.label}</span>
                    </ContextMenuRadioItem>
                  )
                })}
              </ContextMenuRadioGroup>
            </ContextMenuSubContent>
          </ContextMenuSub>
        )
      })}

      {onDeleteRequest && (
        <>
          <ContextMenuSeparator />
          <ContextMenuItem
            className="text-xs text-rose-500 focus:text-rose-600"
            onClick={() => onDeleteRequest(caseData)}
          >
            <Trash2 className="mr-2 size-3.5" />
            Delete
          </ContextMenuItem>
        </>
      )}
    </ContextMenuContent>
  )

  if (isColumns) {
    return (
      <ContextMenu onOpenChange={setIsContextMenuOpen}>
        <ContextMenuTrigger asChild>
          <div
            role="row"
            className={cn(
              "grid w-full items-center border-b border-border/50 pl-3 pr-3",
              rowClassName
            )}
            style={{ gridTemplateColumns }}
          >
            <div role="gridcell" className="flex items-center">
              {checkbox}
            </div>
            <TooltipProvider delayDuration={0} skipDelayDuration={0}>
              <Link
                href={href}
                onClick={handleLinkClick}
                className="col-[2/-1] grid items-center bg-transparent py-1.5 text-left"
                style={{ gridTemplateColumns: "subgrid" }}
              >
                <span className="truncate pr-3 text-xs font-medium text-muted-foreground">
                  {caseData.short_id}
                </span>
                <div className="min-w-0 pr-3">
                  <div className="flex min-w-0 items-center gap-2 overflow-hidden">
                    <span className="truncate text-xs">{caseData.summary}</span>
                    {parentIndicators}
                  </div>
                  {searchMatch}
                </div>
                <ColumnCell>
                  {statusConfig && (
                    <CaseBadge
                      value={caseData.status}
                      label={statusConfig.label}
                      icon={statusConfig.icon}
                      color={statusConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                </ColumnCell>
                <ColumnCell>
                  {priorityConfig && (
                    <CaseBadge
                      value={caseData.priority}
                      label={priorityConfig.label}
                      icon={priorityConfig.icon}
                      color={priorityConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                </ColumnCell>
                <ColumnCell>
                  {severityConfig && (
                    <CaseBadge
                      value={caseData.severity}
                      label={severityConfig.label}
                      icon={severityConfig.icon}
                      color={severityConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                </ColumnCell>
                <ColumnCell>
                  {verdictConfig && (
                    <CaseBadge
                      value={verdictConfig.value}
                      label={verdictConfig.label}
                      icon={verdictConfig.icon}
                      color={verdictConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                </ColumnCell>
                {(visibleColumnIds ?? []).map((columnId) => (
                  <ColumnCell key={columnId}>
                    {columnBadgesById.get(columnId)}
                  </ColumnCell>
                ))}
                <ColumnCell>{tagList}</ColumnCell>
                <ColumnCell>{assignee}</ColumnCell>
                <ColumnCell>
                  <UpdatedAtTimestamp updatedAt={caseData.updated_at} />
                </ColumnCell>
                <ColumnCell>
                  <CreatedAtTimestamp createdAt={caseData.created_at} />
                </ColumnCell>
              </Link>
            </TooltipProvider>
          </div>
        </ContextMenuTrigger>
        {contextMenuContent}
      </ContextMenu>
    )
  }

  return (
    <ContextMenu onOpenChange={setIsContextMenuOpen}>
      <ContextMenuTrigger asChild>
        <div
          className={cn(
            // Use negative margins to extend hover to full width
            "-ml-[18px] flex w-[calc(100%+18px)] items-center gap-3 py-2 pl-3 pr-3 text-left",
            rowClassName
          )}
        >
          {/* Checkbox - flat design, hidden by default, shown on hover or when checked */}
          {checkbox}

          {/* Case ID + Summary + Badges */}
          <TooltipProvider delayDuration={0} skipDelayDuration={0}>
            <Link
              href={href}
              onClick={handleLinkClick}
              className="flex min-w-0 flex-1 items-center gap-3 bg-transparent p-0 text-left"
            >
              <div className="min-w-0 flex-1">
                <div className="flex min-w-0 items-center gap-2 overflow-hidden">
                  <span className="shrink-0 text-xs font-medium text-muted-foreground">
                    {caseData.short_id}
                  </span>
                  <span className="truncate text-xs">{caseData.summary}</span>
                  {parentIndicators}
                  {/* Badges - right next to summary */}
                  {priorityConfig && (
                    <CaseBadge
                      value={caseData.priority}
                      label={priorityConfig.label}
                      icon={priorityConfig.icon}
                      color={priorityConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                  {severityConfig && (
                    <CaseBadge
                      value={caseData.severity}
                      label={severityConfig.label}
                      icon={severityConfig.icon}
                      color={severityConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                  {verdictConfig && (
                    <CaseBadge
                      value={verdictConfig.value}
                      label={verdictConfig.label}
                      icon={verdictConfig.icon}
                      color={verdictConfig.color}
                      className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
                    />
                  )}
                  {/* Custom column badges */}
                  {summaryColumnBadges}
                </div>
                {searchMatch}
              </div>

              {/* Tags - right aligned */}
              {tagList}

              {durationBadges && (
                <div className="flex shrink-0 items-center gap-1">
                  {durationBadges}
                </div>
              )}

              {/* Assignee */}
              {assignee}

              {/* Timestamps */}
              <RowTimestamps
                createdAt={caseData.created_at}
                updatedAt={caseData.updated_at}
              />
            </Link>
          </TooltipProvider>
        </div>
      </ContextMenuTrigger>
      {contextMenuContent}
    </ContextMenu>
  )
}
