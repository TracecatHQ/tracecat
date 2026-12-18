"use client"

import {
  AlertTriangleIcon,
  BoxIcon,
  Calendar,
  ChevronDownIcon,
  Clock3,
  Copy,
  CopyPlus,
  ExternalLinkIcon,
  FolderIcon,
  FolderKanban,
  Leaf,
  MousePointerClickIcon,
  Pencil,
  Sparkles,
  StarIcon,
  TagsIcon,
  Trash2,
  Type,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useRouter, useSearchParams } from "next/navigation"
import {
  memo,
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react"
import type {
  AgentFolderDirectoryItem,
  AgentPresetDirectoryItem,
  AgentTagRead,
  ApprovalRead,
  MCPIntegrationRead,
} from "@/client"
import {
  agentPresetsAddPresetTag,
  agentPresetsGetAgentPreset,
  agentPresetsListAgentPresets,
  agentPresetsRemovePresetTag,
} from "@/client"
import { AgentApprovalsDialog } from "@/components/agents/agent-approvals-dialog"
import { AgentDeleteDescription } from "@/components/agents/agent-preset-delete-dialog"
import {
  AgentSlackBadges,
  type SlackPlacement,
} from "@/components/agents/agent-slack-badges"
import { AgentWorkflowBadges } from "@/components/agents/agent-workflow-badges"
import { OverflowTooltipList } from "@/components/agents/overflow-tooltip-list"
import {
  useAgentCatalogFilterOptions,
  useAgentCatalogFilterState,
} from "@/components/agents/use-agent-catalog-filters"
import { WorkspaceDefaultAgentBadge } from "@/components/agents/workspace-default-agent-badge"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { CollapsibleSection } from "@/components/collapsible-section"
import { ConfirmDestructiveDialog } from "@/components/confirm-destructive-dialog"
import { CopyButton } from "@/components/copy-button"
import {
  FileTreeCommand,
  getFileTreeItems,
  ROOT_FOLDER_NAME,
} from "@/components/dashboard/file-tree-command"
import {
  FilterResetButton,
  ListCount,
  ListViewSelect,
} from "@/components/dashboard/list-controls"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import { FolderNotEmptyDialog } from "@/components/folder-not-empty-dialog"
import {
  getIcon,
  getIconSource,
  getMcpProviderIconId,
  getModelProviderIconId,
  ProviderIcon,
} from "@/components/icons"
import { JsonViewWithControls } from "@/components/json-viewer"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortFieldOption,
  ListSortSelect,
} from "@/components/list-sort-select"
import { CenteredSpinner, Spinner } from "@/components/loading/spinner"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import { BuiltinReadinessBadge } from "@/components/onboarding/builtin-readiness-badge"
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageFilterBar,
  type PageFilterBarProps,
  PageToolbar,
} from "@/components/page-toolbar"
import { RowTimestamps } from "@/components/timestamps"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  RowMenu,
  RowMenuButton,
  RowMenuCheckboxItem,
  RowMenuContent,
  RowMenuGroup,
  RowMenuItem,
  RowMenuPortal,
  RowMenuSeparator,
  RowMenuSub,
  RowMenuSubContent,
  RowMenuSubTrigger,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useAgentSlackPlacements } from "@/hooks/use-agent-channel-bots"
import {
  type AgentDirectoryItem,
  useAgentDirectoryItems,
  useAgentFolders,
  useAgentPresets,
  useAgentTagCatalog,
  useCreateAgentPreset,
  useDeleteAgentPreset,
  useMoveAgentPreset,
  useSetDefaultAgent,
  useUpdateAgentPreset,
} from "@/hooks/use-agent-presets"
import { useBulkDeleteSelection } from "@/hooks/use-bulk-delete-selection"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import {
  type AgentCatalogFilters,
  type AgentWorkflowRef,
  hasAgentCatalogFilters,
  matchesAgentCatalogFilters,
} from "@/lib/agent-catalog-filters"
import { buildDuplicateAgentPresetPayload } from "@/lib/agent-presets"
import type { AgentSessionWithStatus, AgentStatusTone } from "@/lib/agents"
import {
  compareAgentStatusPriority,
  getAgentStatusMetadata,
} from "@/lib/agents"
import type { TracecatApiError } from "@/lib/errors"
import { executionId as splitExecutionId } from "@/lib/event-history"
import { useListMcpIntegrations } from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { cn, reconstructActionType, shortTimeAgo } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const toneIndicatorClasses: Record<AgentStatusTone, string> = {
  danger: "bg-rose-500 shadow-[0_0_0_1.5px_rgba(244,63,94,0.35)]",
  warning: "bg-amber-500 shadow-[0_0_0_1.5px_rgba(245,158,11,0.45)]",
  success: "bg-emerald-500 shadow-[0_0_0_1.5px_rgba(16,185,129,0.35)]",
  info: "bg-sky-500 shadow-[0_0_0_1.5px_rgba(14,165,233,0.3)]",
  neutral: "bg-muted-foreground/50 shadow-[0_0_0_1.5px_rgba(113,113,122,0.25)]",
}

const toneBadgeClasses: Record<AgentStatusTone, string> = {
  danger: "bg-rose-50 text-rose-600 border border-rose-200",
  warning: "bg-amber-50 text-amber-700 border border-amber-200",
  success: "bg-emerald-50 text-emerald-600 border border-emerald-200",
  info: "bg-sky-50 text-sky-600 border border-sky-200",
  neutral: "bg-muted text-muted-foreground border border-border/60",
}

type AgentsBoardProps = {
  sessions?: AgentSessionWithStatus[]
  isLoading: boolean
  error: TracecatApiError | null
  onRetry: () => void
}

export function AgentsBoard({
  sessions,
  isLoading,
  error,
  onRetry,
}: AgentsBoardProps) {
  const [dialogSession, setDialogSession] =
    useState<AgentSessionWithStatus | null>(null)
  const [dialogOpen, setDialogOpen] = useState(false)

  const groupedSessions = useMemo(() => {
    if (!sessions || sessions.length === 0) {
      return []
    }
    const groups = new Map<
      AgentSessionWithStatus["derivedStatus"],
      AgentSessionWithStatus[]
    >()
    for (const session of sessions) {
      const bucket = groups.get(session.derivedStatus) ?? []
      bucket.push(session)
      groups.set(session.derivedStatus, bucket)
    }

    return Array.from(groups.entries())
      .map(([status, items]) => ({
        status,
        items: items.sort(
          (a, b) =>
            new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
        ),
      }))
      .sort((a, b) => compareAgentStatusPriority(a.status, b.status))
  }, [sessions])

  if (isLoading) {
    return (
      <div className="flex h-full w-full items-center justify-center py-20">
        <Spinner className="size-8" />
      </div>
    )
  }

  if (error) {
    const detail =
      typeof error.body?.detail === "string" ? error.body.detail : undefined
    const message =
      detail ??
      error.message ??
      "Something went wrong while fetching the latest agent sessions."

    return (
      <div className="flex h-full w-full items-center justify-center py-10">
        <Alert variant="destructive" className="max-w-xl">
          <AlertTriangleIcon className="size-4" />
          <AlertTitle>Unable to load agents</AlertTitle>
          <AlertDescription className="flex flex-col gap-3 text-sm">
            <span>{message}</span>
            <div>
              <Button variant="secondary" size="sm" onClick={onRetry}>
                Try again
              </Button>
            </div>
          </AlertDescription>
        </Alert>
      </div>
    )
  }

  if (groupedSessions.length === 0) {
    return (
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Leaf className="size-5 text-muted-foreground/60" />
          </EmptyMedia>
          <EmptyTitle>No agent activity yet.</EmptyTitle>
          <EmptyDescription>
            When agents run, they will appear here grouped by their latest
            status.
          </EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-4">
      {groupedSessions.map(({ status, items }, index) => {
        const metadata = getAgentStatusMetadata(
          status as AgentSessionWithStatus["derivedStatus"]
        )
        return (
          <CollapsibleSection
            key={status}
            node={
              <div className="flex items-center gap-3">
                <div className="flex items-center gap-2 text-sm font-medium">
                  <StatusIndicator tone={metadata.tone} />
                  <span>{metadata.label}</span>
                </div>
                <span
                  className={cn(
                    "rounded-full px-2 py-0.5 text-xs",
                    toneBadgeClasses[metadata.tone]
                  )}
                >
                  {items.length}
                </span>
              </div>
            }
            size="lg"
            iconSize="lg"
            showToggleText={false}
            defaultIsOpen={index === 0}
          >
            <div className="space-y-2 pb-1">
              {items.map((session) => (
                <AgentSessionCard
                  key={session.id}
                  session={session}
                  onReviewApprovals={() => {
                    setDialogSession(session)
                    setDialogOpen(true)
                  }}
                />
              ))}
            </div>
          </CollapsibleSection>
        )
      })}
      <AgentApprovalsDialog
        session={dialogSession}
        open={dialogOpen}
        onOpenChange={(open) => {
          setDialogOpen(open)
          if (!open) {
            setDialogSession(null)
          }
        }}
        onSubmitted={onRetry}
      />
    </div>
  )
}

function StatusIndicator({
  tone,
  className,
}: {
  tone: AgentStatusTone
  className?: string
}) {
  return (
    <span
      className={cn(
        "inline-flex size-3 rounded-full",
        toneIndicatorClasses[tone],
        className
      )}
      aria-hidden="true"
    />
  )
}

function isEmptyObjectOrArray(value: unknown): boolean {
  if (Array.isArray(value)) {
    return value.length === 0
  }
  if (value && typeof value === "object") {
    return Object.keys(value).length === 0
  }
  return false
}

function normalizePayload(raw: unknown): {
  value: unknown
  hasValue: boolean
} {
  if (raw === null || raw === undefined) {
    return { value: null, hasValue: false }
  }

  if (typeof raw === "string") {
    const trimmed = raw.trim()
    if (!trimmed) {
      return { value: null, hasValue: false }
    }
    try {
      const parsed = JSON.parse(trimmed)
      if (parsed === null) {
        return { value: null, hasValue: false }
      }
      return { value: parsed, hasValue: !isEmptyObjectOrArray(parsed) }
    } catch {
      return { value: trimmed, hasValue: true }
    }
  }

  if (Array.isArray(raw)) {
    return { value: raw, hasValue: raw.length > 0 }
  }

  if (typeof raw === "object") {
    return { value: raw, hasValue: !isEmptyObjectOrArray(raw) }
  }

  return { value: raw, hasValue: true }
}

function getAgentCorrelationId(sessionId: string): string {
  if (sessionId.startsWith("agent/")) {
    return sessionId
  }
  return `agent/${sessionId}`
}

function AgentSessionCard({
  session,
  onReviewApprovals,
}: {
  session: AgentSessionWithStatus
  onReviewApprovals?: (session: AgentSessionWithStatus) => void
}) {
  const workspaceId = useWorkspaceId()
  const createdAt = new Date(session.created_at)
  const correlationId = getAgentCorrelationId(session.id)
  const [expandedApprovals, setExpandedApprovals] = useState<Set<string>>(
    new Set()
  )

  const toggleApprovalExpanded = (approvalId: string) => {
    setExpandedApprovals((prev) => {
      const next = new Set(prev)
      if (next.has(approvalId)) {
        next.delete(approvalId)
      } else {
        next.add(approvalId)
      }
      return next
    })
  }
  const humanizeActionRef = (ref: string): string =>
    ref
      .replace(/[_-]+/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .replace(/\b\w/g, (char) => char.toUpperCase())
  const pendingApprovals =
    session.pendingApprovalCount > 0
      ? (session.approvals?.filter(
          (approval) => approval.status === "pending"
        ) ?? [])
      : []

  const completedApprovals =
    session.approvals?.filter((approval) => approval.status !== "pending") ?? []
  const sortedCompletedApprovals = [...completedApprovals].sort((a, b) => {
    const aTime = a.approved_at ?? a.created_at
    const bTime = b.approved_at ?? b.created_at
    return new Date(bTime ?? 0).getTime() - new Date(aTime ?? 0).getTime()
  })

  const formatWorkflowLabel = (
    summary?: AgentSessionWithStatus["parent_workflow"]
  ): JSX.Element => {
    if (!summary) return <span>Unknown workflow</span>
    return (
      <span className="flex items-center gap-1.5">
        <span>{summary.title}</span>
        {summary.alias && (
          <Badge variant="secondary" className="text-[10px] px-1.5 py-0">
            {summary.alias}
          </Badge>
        )}
      </span>
    )
  }

  const parentWorkflowLabel = session.parent_workflow ? (
    formatWorkflowLabel(session.parent_workflow)
  ) : (
    <span>Unknown workflow</span>
  )

  let rootWorkflowSummary = session.root_workflow ?? null
  if (
    rootWorkflowSummary &&
    session.parent_workflow &&
    rootWorkflowSummary.id === session.parent_workflow.id
  ) {
    rootWorkflowSummary = null
  }
  const rootWorkflowLabel = rootWorkflowSummary
    ? formatWorkflowLabel(rootWorkflowSummary)
    : null

  const sessionActionLabel =
    session.action_title ??
    (session.action_ref ? humanizeActionRef(session.action_ref) : null)

  const workflowLinks = [
    {
      label: "Workflow",
      formattedLabel: parentWorkflowLabel,
      workflowId: session.parent_id,
      executionId: session.parent_run_id,
    },
    // Only include root workflow if it's different from parent workflow
    ...(rootWorkflowSummary
      ? [
          {
            label: "Root workflow",
            formattedLabel: rootWorkflowLabel,
            workflowId: session.root_id,
            executionId: session.root_run_id,
          },
        ]
      : []),
  ]
    .filter(
      (
        item
      ): item is {
        label: string
        formattedLabel: JSX.Element | null
        workflowId: string
        executionId: string
      } => Boolean(item.workflowId && item.executionId)
    )
    .map(({ label, formattedLabel, executionId: fullExecutionId }) => {
      const { wf, exec } = splitExecutionId(fullExecutionId)
      return {
        label,
        formattedLabel,
        href: `/workspaces/${workspaceId}/workflows/${encodeURIComponent(wf)}/executions/${encodeURIComponent(exec)}`,
        tooltip: `${wf}/${exec}`,
      }
    })

  return (
    <div className="rounded-xl border border-border/60 bg-card px-4 py-3 shadow-sm transition hover:border-border">
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <StatusIndicator tone={session.statusTone} className="size-2.5" />
            <span className="text-sm font-semibold">
              {sessionActionLabel ?? `Session ${session.id.slice(0, 8)}`}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>{createdAt.toLocaleString()}</span>
            <span aria-hidden="true">•</span>
            <span>{shortTimeAgo(createdAt)}</span>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <span className="flex items-center gap-1">
            <span className="text-foreground/65">Session ID:</span>
            <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]">
              {session.id}
            </code>
            <CopyButton
              value={correlationId}
              toastMessage="Copied tracecat correlation ID"
              tooltipMessage="Copy tracecat correlation ID (agent/<session_id>)"
            />
          </span>
          {session.pendingApprovalCount > 0 && (
            <span
              className={cn(
                "rounded-full px-2 py-0.5 text-xs font-medium",
                toneBadgeClasses[session.statusTone]
              )}
            >
              {session.pendingApprovalCount} pending approval
              {session.pendingApprovalCount > 1 ? "s" : ""}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {workflowLinks.map((detail, index) => (
            <span key={detail.label} className="flex items-center gap-2">
              {index > 0 && <span aria-hidden="true">•</span>}
              <Link
                href={detail.href}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5"
                title={detail.label}
              >
                <WorkflowIcon className="size-3.5 text-foreground/50" />
                {detail.formattedLabel}
                <ExternalLinkIcon className="size-3" />
              </Link>
            </span>
          ))}
          {sessionActionLabel ? (
            <>
              <span aria-hidden="true">•</span>
              <span className="inline-flex items-center gap-1.5">
                <BoxIcon className="size-3.5 text-foreground/50" />
                {sessionActionLabel}
              </span>
            </>
          ) : null}
        </div>
        {sortedCompletedApprovals.length > 0 && (
          <div className="flex flex-col gap-1 pt-1">
            <span className="text-xs font-semibold text-muted-foreground">
              Recent decisions
            </span>
            <div className="flex flex-col gap-1.5">
              {sortedCompletedApprovals.map((approval) => {
                const approverUserId = approval.approved_by ?? null
                const decisionPayload = approval.decision as unknown
                const decisionKind =
                  typeof decisionPayload === "object" &&
                  decisionPayload !== null &&
                  "kind" in decisionPayload &&
                  typeof (decisionPayload as { kind?: unknown }).kind ===
                    "string"
                    ? (decisionPayload as { kind: string }).kind
                    : null
                const hasOverrideArgs =
                  decisionKind === "tool-approved" &&
                  typeof decisionPayload === "object" &&
                  decisionPayload !== null &&
                  "override_args" in decisionPayload &&
                  (decisionPayload as { override_args?: unknown })
                    .override_args !== undefined
                const decisionLabel =
                  approval.status === "approved"
                    ? hasOverrideArgs
                      ? "Approved with overrides"
                      : "Approved"
                    : "Rejected"
                const decisionTime = approval.approved_at
                  ? shortTimeAgo(new Date(approval.approved_at))
                  : approval.created_at
                    ? shortTimeAgo(new Date(approval.created_at))
                    : null
                const reasonText =
                  approval.reason && approval.reason.length > 0
                    ? ` — ${approval.reason}`
                    : ""
                const actionTypeKey = approval.tool_name
                  ? reconstructActionType(approval.tool_name)
                  : "unknown"
                const actionLabel = approval.tool_name
                  ? actionTypeKey
                  : "Unknown action"
                const { value: toolArgsValue, hasValue: hasToolArgs } =
                  normalizePayload(approval.tool_call_args)
                const { value: decisionValue, hasValue: hasDecisionValue } =
                  normalizePayload(decisionPayload)
                const hasExpandableContent = hasToolArgs || hasDecisionValue

                return (
                  <button
                    type="button"
                    key={approval.id}
                    onClick={() => {
                      if (hasExpandableContent) {
                        toggleApprovalExpanded(approval.id)
                      }
                    }}
                    className="w-full text-left flex items-start gap-2 rounded-md border border-border/50 bg-muted/20 px-2 py-1.5 transition-colors hover:bg-muted/30 disabled:opacity-50"
                    disabled={!hasExpandableContent}
                  >
                    <div className="flex size-7 items-center justify-center rounded-full bg-muted text-[11px] text-muted-foreground">
                      {approverUserId ? "✓" : "?"}
                    </div>
                    <div className="flex min-w-0 w-full flex-col gap-0.5">
                      <div className="flex min-w-0 items-start justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-2">
                          {getIcon(actionTypeKey, {
                            className: "size-5 shrink-0",
                          })}
                          <span className="truncate text-xs font-medium text-foreground">
                            {actionLabel}
                          </span>
                        </div>
                        {hasExpandableContent ? (
                          <Collapsible
                            open={expandedApprovals.has(approval.id)}
                            onOpenChange={() =>
                              toggleApprovalExpanded(approval.id)
                            }
                          >
                            <CollapsibleTrigger asChild>
                              <span
                                onClick={(e) => e.stopPropagation()}
                                className="flex shrink-0 text-[11px] font-medium text-muted-foreground/80 hover:text-muted-foreground transition-colors"
                              >
                                <ChevronDownIcon className="size-3.5 transition-transform data-[state=open]:rotate-180" />
                              </span>
                            </CollapsibleTrigger>
                          </Collapsible>
                        ) : null}
                      </div>
                      <span className="text-[11px] text-muted-foreground">
                        {decisionLabel}
                        {hasOverrideArgs ? " • Overrides applied" : ""}
                        {approverUserId ? " by user" : ""}
                        {decisionTime ? ` • ${decisionTime}` : ""}
                        {reasonText}
                      </span>
                      {hasExpandableContent ? (
                        <Collapsible
                          open={expandedApprovals.has(approval.id)}
                          onOpenChange={() =>
                            toggleApprovalExpanded(approval.id)
                          }
                        >
                          <CollapsibleContent
                            onClick={(e) => e.stopPropagation()}
                          >
                            <div className="mt-2 flex flex-col gap-3 text-xs">
                              {hasToolArgs ? (
                                <div className="flex flex-col gap-1.5">
                                  <span className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                                    Original args
                                  </span>
                                  <JsonViewWithControls
                                    src={toolArgsValue}
                                    defaultExpanded={true}
                                    showControls={false}
                                    className="text-xs"
                                  />
                                </div>
                              ) : null}
                              {hasDecisionValue ? (
                                <div className="flex flex-col gap-1.5">
                                  <span className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                                    {approval.status === "approved"
                                      ? hasOverrideArgs
                                        ? "Override payload"
                                        : "Decision payload"
                                      : "Rejection payload"}
                                  </span>
                                  <JsonViewWithControls
                                    src={decisionValue}
                                    defaultExpanded={true}
                                    showControls={false}
                                    className="text-xs"
                                  />
                                </div>
                              ) : null}
                            </div>
                          </CollapsibleContent>
                        </Collapsible>
                      ) : null}
                    </div>
                  </button>
                )
              })}
            </div>
          </div>
        )}
        {pendingApprovals.length > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-amber-700">
            <div className="flex flex-wrap gap-2">
              {pendingApprovals.map((approval: ApprovalRead) => {
                const actionTypeKey = approval.tool_name
                  ? reconstructActionType(approval.tool_name)
                  : "unknown"
                const toolLabel = approval.tool_name
                  ? actionTypeKey
                  : "Unknown tool"
                return (
                  <span
                    key={approval.id}
                    className="flex items-center gap-1.5 rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 font-medium"
                  >
                    {getIcon(actionTypeKey, {
                      className: "size-5 shrink-0",
                    })}
                    <span>Awaiting {toolLabel}</span>
                  </span>
                )
              })}
            </div>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => onReviewApprovals?.(session)}
              className="shrink-0"
            >
              Review approvals
            </Button>
          </div>
        )}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// AgentsDashboard — catalog view with folder navigation
// ---------------------------------------------------------------------------

type AgentsSortField = "updated_at" | "created_at" | "name"
type AgentsSortDirection = "asc" | "desc"
type AgentsSortValue = {
  field: AgentsSortField
  direction: AgentsSortDirection
}
type AgentsViewMode = "folders" | "list"

const DEFAULT_AGENT_SORT: AgentsSortValue = {
  field: "updated_at",
  direction: "desc",
}

enum AgentActiveDialog {
  FolderCreate,
  FolderRename,
  PresetMove,
  Delete,
}

const ROW_NAME_COLUMN_CLASS = "min-w-0 w-[340px] shrink-0 truncate text-xs"

function parseAgentsViewMode(value: string | null): AgentsViewMode {
  return value === "list" ? "list" : "folders"
}

function normalizeAgentFolderPath(rawPath: string | null): string {
  if (!rawPath || rawPath === "/") {
    return "/"
  }
  const withLeadingSlash = rawPath.startsWith("/") ? rawPath : `/${rawPath}`
  return withLeadingSlash.endsWith("/") && withLeadingSlash !== "/"
    ? withLeadingSlash.slice(0, -1)
    : withLeadingSlash
}

function getAgentItemName(item: AgentDirectoryItem): string {
  return item.name
}

function compareAgentItemsBySort(
  a: AgentDirectoryItem,
  b: AgentDirectoryItem,
  sortBy: AgentsSortValue
): number {
  // Keep folders pinned above presets regardless of sort.
  if (a.type !== b.type) {
    return a.type === "folder" ? -1 : 1
  }
  const direction = sortBy.direction === "asc" ? 1 : -1

  if (sortBy.field === "name") {
    return (
      getAgentItemName(a).localeCompare(getAgentItemName(b), undefined, {
        numeric: true,
        sensitivity: "base",
      }) * direction
    )
  }

  const aTimestamp = Date.parse(a[sortBy.field])
  const bTimestamp = Date.parse(b[sortBy.field])
  if (aTimestamp !== bTimestamp) {
    if (Number.isNaN(aTimestamp) && Number.isNaN(bTimestamp)) {
      return 0
    }
    if (Number.isNaN(aTimestamp)) {
      return 1
    }
    if (Number.isNaN(bTimestamp)) {
      return -1
    }
    return (aTimestamp - bTimestamp) * direction
  }
  return (
    getAgentItemName(a).localeCompare(getAgentItemName(b), undefined, {
      numeric: true,
      sensitivity: "base",
    }) * direction
  )
}

function AgentPresetTagPills({
  tags,
}: {
  tags?: Array<{ id: string; name: string; color?: string | null }> | null
}) {
  if (!tags || tags.length === 0) {
    return null
  }
  return (
    <div className="flex min-w-0 items-center gap-1">
      {tags.slice(0, 3).map((tag) => (
        <span
          key={tag.id}
          className={cn(
            "inline-flex h-5 max-w-[110px] items-center truncate rounded-full px-2 text-[10px] font-medium",
            !tag.color && "bg-muted text-muted-foreground"
          )}
          style={
            tag.color
              ? {
                  backgroundColor: `${tag.color}20`,
                  color: tag.color,
                }
              : undefined
          }
        >
          {tag.name}
        </span>
      ))}
      {tags.length > 3 && (
        <span className="text-[10px] text-muted-foreground">
          +{tags.length - 3}
        </span>
      )}
    </div>
  )
}

// -- Inline dialogs ----------------------------------------------------------

export function AgentFolderCreateDialog({
  open,
  onOpenChange,
  currentPath,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  currentPath: string
}) {
  const workspaceId = useWorkspaceId()
  const { createFolder, createFolderIsPending } = useAgentFolders(workspaceId, {
    enabled: open,
  })
  const [name, setName] = useState("")

  useEffect(() => {
    if (open) {
      setName("")
    }
  }, [open])

  const handleSubmit = async () => {
    if (!name.trim()) return
    try {
      await createFolder({
        name: name.trim(),
        parent_path: currentPath === "/" ? undefined : currentPath,
      })
      onOpenChange(false)
    } catch {
      // toast handled by hook
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Create folder</DialogTitle>
          <DialogDescription>
            Create a new folder to organize your agents.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="py-2">
            <Input
              placeholder="Folder name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  void handleSubmit()
                }
              }}
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleSubmit()}
            disabled={createFolderIsPending || !name.trim()}
          >
            {createFolderIsPending ? <Spinner className="mr-2 size-4" /> : null}
            Create folder
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function AgentFolderRenameDialog({
  open,
  onOpenChange,
  folder,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  folder: AgentFolderDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { updateFolder, updateFolderIsPending } = useAgentFolders(workspaceId, {
    enabled: open,
  })
  const [name, setName] = useState("")

  useEffect(() => {
    if (open) {
      setName(folder.name)
    }
  }, [open, folder])

  const handleSubmit = async () => {
    if (!name.trim()) return
    try {
      await updateFolder({ folderId: folder.id, name: name.trim() })
      onOpenChange(false)
    } catch {
      // toast handled by hook
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(isOpen) => {
        onOpenChange(isOpen)
      }}
    >
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Rename folder</DialogTitle>
          <DialogDescription>
            Enter a new name for the folder.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="py-2">
            <Input
              placeholder="New folder name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  void handleSubmit()
                }
              }}
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleSubmit()}
            disabled={updateFolderIsPending || !name.trim()}
          >
            {updateFolderIsPending ? (
              <Spinner className="mr-2 size-4" />
            ) : (
              <Pencil className="mr-2 size-4" />
            )}
            Rename
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function AgentPresetMoveDialog({
  open,
  onOpenChange,
  preset,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  preset: AgentPresetDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { moveAgentPreset, moveAgentPresetIsPending } =
    useMoveAgentPreset(workspaceId)
  const { folders } = useAgentFolders(workspaceId, { enabled: open })
  const [selectedFolder, setSelectedFolder] = useState<string | null>(null)
  const [openFolderSelect, setOpenFolderSelect] = useState(false)

  useEffect(() => {
    if (open) {
      setSelectedFolder(null)
    }
  }, [open])

  const handleMove = async () => {
    try {
      await moveAgentPreset({
        presetId: preset.id,
        folder_path: selectedFolder || "/",
      })
      onOpenChange(false)
    } catch {
      // toast handled by hook
    }
  }

  // getFileTreeItems expects WorkflowFolderRead[] but AgentFolderRead[] is structurally identical.
  const fileTreeItems = getFileTreeItems(folders as never)

  const handleSelectFolder = (path: string) => {
    setSelectedFolder(path)
    setOpenFolderSelect(false)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md" className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Move agent</DialogTitle>
          <DialogDescription>
            Choose a folder to move{" "}
            <span className="font-medium">{preset.name}</span> to.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="flex w-full items-center py-4">
            <Popover
              modal
              open={openFolderSelect}
              onOpenChange={setOpenFolderSelect}
            >
              <PopoverTrigger asChild>
                <Button
                  variant="outline"
                  role="combobox"
                  aria-expanded={openFolderSelect}
                  className="flex w-96 max-w-full min-w-0 justify-between overflow-hidden"
                >
                  {selectedFolder ? (
                    <div className="flex min-w-0 flex-1 items-center gap-2">
                      <FolderIcon className="size-4 shrink-0" />
                      <span
                        className="truncate"
                        title={
                          selectedFolder === "/"
                            ? ROOT_FOLDER_NAME
                            : selectedFolder
                        }
                      >
                        {selectedFolder === "/"
                          ? ROOT_FOLDER_NAME
                          : selectedFolder}
                      </span>
                    </div>
                  ) : (
                    <div className="flex items-center gap-2">
                      Select a folder...
                    </div>
                  )}
                  <ChevronDownIcon className="ml-2 size-4 shrink-0 opacity-50" />
                </Button>
              </PopoverTrigger>
              <PopoverContent
                className="w-[--radix-popover-trigger-width] overflow-hidden p-0"
                portal={true}
              >
                <FileTreeCommand
                  items={fileTreeItems}
                  onSelect={handleSelectFolder}
                />
              </PopoverContent>
            </Popover>
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleMove()}
            disabled={moveAgentPresetIsPending || !selectedFolder}
          >
            {moveAgentPresetIsPending ? "Moving..." : "Move"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function AgentItemDeleteDialog({
  open,
  onOpenChange,
  item,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  item: AgentDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { deleteAgentPreset, deleteAgentPresetIsPending } =
    useDeleteAgentPreset(workspaceId)

  if (item.type === "folder") {
    return (
      <FolderNotEmptyDialog
        open={open}
        onOpenChange={onOpenChange}
        folderId={item.id}
        folderName={item.name}
        numItems={item.num_items}
        itemNoun="agents and folders"
      />
    )
  }

  return (
    <ConfirmDestructiveDialog
      open={open}
      onOpenChange={onOpenChange}
      title="Delete agent"
      description={<AgentDeleteDescription name={item.name} />}
      identifier={{ label: "Agent slug", value: item.slug }}
      confirmPhrase={item.slug}
      confirmLabel="Delete"
      isPending={deleteAgentPresetIsPending}
      onConfirm={async () => {
        await deleteAgentPreset({ presetId: item.id, presetName: item.name })
        onOpenChange(false)
      }}
    />
  )
}

// -- Context menu actions ----------------------------------------------------

type DefaultAgentActions = {
  presetId: string | null
  canSet: boolean
  isPending: boolean
  onSet: (presetId: string) => void
}

function AgentFolderContextActions({
  item,
  setActiveDialog,
  setSelectedItem,
  canUpdateAgent,
  canDeleteAgent,
}: {
  item: AgentFolderDirectoryItem
  setActiveDialog: (dialog: AgentActiveDialog | null) => void
  setSelectedItem: (item: AgentDirectoryItem) => void
  canUpdateAgent: boolean
  canDeleteAgent: boolean
}) {
  const workspaceId = useWorkspaceId()
  const { deleteFolder } = useAgentFolders(workspaceId, { enabled: false })
  return (
    <RowMenuGroup>
      <RowMenuItem
        className="text-xs"
        onClick={(e) => e.stopPropagation()}
        onSelect={(e) => {
          e.stopPropagation()
          navigator.clipboard.writeText(item.id)
          toast({ title: "Copied", description: "Folder ID copied" })
        }}
      >
        <Copy className="mr-2 size-3.5" />
        Copy folder ID
      </RowMenuItem>
      {canUpdateAgent ? (
        <RowMenuItem
          className="text-xs"
          onClick={(e) => e.stopPropagation()}
          onSelect={(e) => {
            e.stopPropagation()
            setSelectedItem(item)
            setActiveDialog(AgentActiveDialog.FolderRename)
          }}
        >
          <Pencil className="mr-2 size-3.5" />
          Rename folder
        </RowMenuItem>
      ) : null}
      {canDeleteAgent ? (
        <>
          <RowMenuSeparator />
          <RowMenuItem
            className="text-xs text-rose-500 focus:text-rose-600"
            onClick={(e) => e.stopPropagation()}
            onSelect={(e) => {
              e.stopPropagation()
              if (item.num_items === 0) {
                void deleteFolder({ folderId: item.id }).catch(() => {
                  // The mutation hook reports failures.
                })
                return
              }
              setSelectedItem(item)
              setActiveDialog(AgentActiveDialog.Delete)
            }}
          >
            <Trash2 className="mr-2 size-3.5" />
            Delete
          </RowMenuItem>
        </>
      ) : null}
    </RowMenuGroup>
  )
}

function AgentPresetContextActions({
  item,
  setActiveDialog,
  setSelectedItem,
  availableTags,
  areTagsLoading = false,
  onDuplicate,
  duplicateDisabled = false,
  canUpdateAgent: canUpdateAgentScope,
  canDeleteAgent: canDeleteAgentScope,
  canDuplicateAgent,
  organizationEnabled = true,
  defaultAgentActions,
}: {
  item: AgentPresetDirectoryItem
  setActiveDialog: (dialog: AgentActiveDialog | null) => void
  setSelectedItem: (item: AgentDirectoryItem) => void
  availableTags?: AgentTagRead[]
  areTagsLoading?: boolean
  onDuplicate?: (item: AgentPresetDirectoryItem) => void
  duplicateDisabled?: boolean
  canUpdateAgent: boolean
  canDeleteAgent: boolean
  canDuplicateAgent: boolean
  /** Whether folder/tag organization (agent add-ons) is available. */
  organizationEnabled?: boolean
  defaultAgentActions: DefaultAgentActions
}) {
  const workspaceId = useWorkspaceId()
  const queryClient = useQueryClient()
  // Managed presets cannot be changed, moved, retagged or deleted.
  const { isManaged } = useManagedResources()
  const isLocked = isManaged("agent_preset", item.id)
  const canUpdateAgent = canUpdateAgentScope && !isLocked
  const canDeleteAgent = canDeleteAgentScope && !isLocked
  const canOrganize = canUpdateAgent && organizationEnabled
  const { updateAgentPreset, updateAgentPresetIsPending } =
    useUpdateAgentPreset(workspaceId)
  return (
    <RowMenuGroup>
      <RowMenuItem
        className="text-xs"
        onClick={(e) => e.stopPropagation()}
        asChild
      >
        <Link
          href={`/workspaces/${workspaceId}/agents/${item.id}`}
          target="_blank"
          rel="noopener noreferrer"
        >
          <ExternalLinkIcon className="mr-2 size-3.5" />
          Open in new tab
        </Link>
      </RowMenuItem>
      {defaultAgentActions.canSet ? (
        <RowMenuItem
          className="text-xs"
          disabled={
            defaultAgentActions.isPending ||
            defaultAgentActions.presetId === item.id
          }
          onClick={(e) => e.stopPropagation()}
          onSelect={(e) => {
            e.stopPropagation()
            defaultAgentActions.onSet(item.id)
          }}
        >
          <StarIcon className="mr-2 size-3.5" />
          Make default
        </RowMenuItem>
      ) : null}
      {canUpdateAgent ? (
        <RowMenuCheckboxItem
          className="text-xs"
          checked={item.use_in_chat}
          disabled={updateAgentPresetIsPending}
          onClick={(e) => e.stopPropagation()}
          onSelect={(e) => e.stopPropagation()}
          onCheckedChange={(checked) => {
            void updateAgentPreset({
              presetId: item.id,
              use_in_chat: checked,
            }).catch(() => {})
          }}
        >
          Use in chat
        </RowMenuCheckboxItem>
      ) : null}
      {canOrganize ? (
        <RowMenuItem
          className="text-xs"
          onClick={(e) => e.stopPropagation()}
          onSelect={(e) => {
            e.stopPropagation()
            setSelectedItem(item)
            setActiveDialog(AgentActiveDialog.PresetMove)
          }}
        >
          <FolderKanban className="mr-2 size-3.5" />
          Move to folder
        </RowMenuItem>
      ) : null}
      {canOrganize ? (
        availableTags && availableTags.length > 0 ? (
          <RowMenuSub>
            <RowMenuSubTrigger
              className="text-xs"
              onClick={(e) => e.stopPropagation()}
            >
              <TagsIcon className="mr-2 size-3.5" />
              Tags
            </RowMenuSubTrigger>
            <RowMenuPortal>
              <RowMenuSubContent>
                {availableTags.map((tag) => {
                  const hasTag = item.tags?.some((t) => t.id === tag.id)
                  return (
                    <RowMenuCheckboxItem
                      key={tag.id}
                      className="text-xs"
                      checked={hasTag}
                      onClick={async (e) => {
                        e.stopPropagation()
                        try {
                          if (hasTag) {
                            await agentPresetsRemovePresetTag({
                              presetId: item.id,
                              tagId: tag.id,
                              workspaceId,
                            })
                            toast({
                              title: "Tag removed",
                              description: `Removed tag "${tag.name}" from agent`,
                            })
                          } else {
                            await agentPresetsAddPresetTag({
                              presetId: item.id,
                              workspaceId,
                              requestBody: { tag_id: tag.id },
                            })
                            toast({
                              title: "Tag added",
                              description: `Added tag "${tag.name}" to agent`,
                            })
                          }
                          await Promise.all([
                            queryClient.invalidateQueries({
                              queryKey: ["agent-presets", workspaceId],
                            }),
                            queryClient.invalidateQueries({
                              queryKey: ["agent-directory-items", workspaceId],
                            }),
                            queryClient.invalidateQueries({
                              queryKey: ["agent-preset", workspaceId, item.id],
                            }),
                          ])
                        } catch (error) {
                          console.error("Failed to modify tag:", error)
                          toast({
                            title: "Error",
                            description: `Failed to ${hasTag ? "remove" : "add"} tag`,
                            variant: "destructive",
                          })
                        }
                      }}
                    >
                      <div
                        className="mr-2 flex size-2 rounded-full"
                        style={{
                          backgroundColor: tag.color || undefined,
                        }}
                      />
                      <span>{tag.name}</span>
                    </RowMenuCheckboxItem>
                  )
                })}
              </RowMenuSubContent>
            </RowMenuPortal>
          </RowMenuSub>
        ) : areTagsLoading ? (
          <RowMenuItem
            className="!bg-transparent text-xs !text-muted-foreground"
            onClick={(e) => e.stopPropagation()}
          >
            <TagsIcon className="mr-2 size-3.5" />
            <span>Loading tags...</span>
          </RowMenuItem>
        ) : (
          <RowMenuItem
            className="!bg-transparent text-xs !text-muted-foreground hover:cursor-not-allowed"
            onClick={(e) => e.stopPropagation()}
          >
            <TagsIcon className="mr-2 size-3.5" />
            <span>No tags available</span>
          </RowMenuItem>
        )
      ) : null}
      <RowMenuItem
        className="text-xs"
        onClick={(e) => e.stopPropagation()}
        onSelect={(e) => {
          e.stopPropagation()
          navigator.clipboard.writeText(item.id)
          toast({ title: "Copied", description: "Agent ID copied" })
        }}
      >
        <Copy className="mr-2 size-3.5" />
        Copy agent ID
      </RowMenuItem>
      {onDuplicate && canDuplicateAgent ? (
        <RowMenuItem
          className="text-xs"
          disabled={duplicateDisabled}
          onClick={(e) => {
            e.stopPropagation()
            onDuplicate(item)
          }}
        >
          <CopyPlus className="mr-2 size-3.5" />
          Duplicate agent
        </RowMenuItem>
      ) : null}
      {canDeleteAgent ? (
        <>
          <RowMenuSeparator />
          <RowMenuItem
            className="text-xs text-rose-500 focus:text-rose-600"
            onClick={(e) => e.stopPropagation()}
            onSelect={(e) => {
              e.stopPropagation()
              setSelectedItem(item)
              setActiveDialog(AgentActiveDialog.Delete)
            }}
          >
            <Trash2 className="mr-2 size-3.5" />
            Delete
          </RowMenuItem>
        </>
      ) : null}
    </RowMenuGroup>
  )
}

// -- Row components ----------------------------------------------------------

const TOOL_SOURCE_TILE_CAP = 8

function ToolSourceTiles({
  groups,
  renderIcon,
}: {
  groups: string[][]
  renderIcon: (name: string) => ReactNode
}) {
  return (
    <>
      {groups.slice(0, TOOL_SOURCE_TILE_CAP).map((names) => (
        <Tooltip key={names[0]}>
          <TooltipTrigger asChild>
            <span role="img" aria-label={names.join(", ")}>
              {renderIcon(names[0])}
            </span>
          </TooltipTrigger>
          <TooltipContent>{names.join(", ")}</TooltipContent>
        </Tooltip>
      ))}
      {groups.length > TOOL_SOURCE_TILE_CAP && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="shrink-0 text-[11px] text-muted-foreground">
              +{groups.length - TOOL_SOURCE_TILE_CAP}
            </span>
          </TooltipTrigger>
          <TooltipContent>
            <OverflowTooltipList
              items={groups
                .slice(TOOL_SOURCE_TILE_CAP)
                .flat()
                .map((name) => ({ key: name, label: name }))}
            />
          </TooltipContent>
        </Tooltip>
      )}
    </>
  )
}

type McpIntegrationsBySlug = Map<string, MCPIntegrationRead>

const NO_MCP_INTEGRATIONS: McpIntegrationsBySlug = new Map()

const NO_WORKFLOWS: AgentWorkflowRef[] = []
const NO_SLACK_PLACEMENTS: SlackPlacement[] = []

function pluralize(count: number, singular: string): string {
  return `${count} ${count === 1 ? singular : `${singular}s`}`
}

/**
 * Label a preset's tool total: registry tools plus the tools of its remote MCP
 * integrations. Integrations whose tools cannot be counted are listed after
 * it instead: stdio servers, and remote ones with no known tools (not loaded
 * or not discovered yet).
 */
function getToolCountLabel(
  toolCount: number,
  mcpSlugs: string[],
  mcpBySlug: McpIntegrationsBySlug
): string {
  let tools = toolCount
  let stdio = 0
  let uncounted = 0
  for (const slug of mcpSlugs) {
    const integration = mcpBySlug.get(slug)
    if (integration?.server_type === "stdio") {
      stdio += 1
      continue
    }
    const count =
      integration?.tools?.filter(
        (tool) => tool.enabled !== false && tool.status !== "missing"
      ).length ?? 0
    if (count > 0) tools += count
    else uncounted += 1
  }
  const parts: string[] = []
  if (tools > 0) parts.push(pluralize(tools, "tool"))
  if (uncounted > 0) parts.push(`${uncounted} MCP`)
  if (stdio > 0) parts.push(`${stdio} stdio MCP`)
  return parts.join(" + ")
}

const AgentToolSources = memo(function AgentToolSources({
  summary,
  mcpBySlug,
}: {
  summary: AgentPresetDirectoryItem["tool_summary"]
  mcpBySlug: McpIntegrationsBySlug
}) {
  const {
    tool_count: toolCount = 0,
    namespaces: toolNamespaces = [],
    mcp_slugs: mcpSlugs = [],
  } = summary ?? {}
  if (toolCount === 0 && mcpSlugs.length === 0) {
    return null
  }

  const sources = new Map<object | string, string[]>()
  for (const namespace of toolNamespaces) {
    const source = getIconSource(namespace)
    const names = sources.get(source) ?? []
    names.push(namespace)
    sources.set(source, names)
  }
  const namespaces = [...sources.values()]

  return (
    <div
      data-testid="tool-sources"
      className="flex min-w-0 items-center gap-1 overflow-hidden"
    >
      <ToolSourceTiles
        groups={namespaces}
        renderIcon={(namespace) =>
          getIcon(namespace, { className: "size-5 rounded border" })
        }
      />
      {mcpSlugs.length > 0 ? (
        <>
          {namespaces.length > 0 ? (
            <span
              role="separator"
              aria-orientation="vertical"
              className="mx-1 h-3.5 w-px bg-border"
            />
          ) : null}
          <ToolSourceTiles
            groups={mcpSlugs.map((slug) => [slug])}
            renderIcon={(slug) => (
              <ProviderIcon
                providerId={getMcpProviderIconId(slug)}
                className="size-5 rounded border"
              />
            )}
          />
        </>
      ) : null}
      <span className="ml-1.5 whitespace-nowrap text-[11px] text-muted-foreground">
        {getToolCountLabel(toolCount, mcpSlugs, mcpBySlug)}
      </span>
    </div>
  )
})

function AgentCatalogRow({
  item,
  selection,
  onOpenPreset,
  onOpenFolder,
  setSelectedItem,
  setActiveDialog,
  availableTags,
  areTagsLoading,
  onDuplicate,
  duplicateDisabled,
  canUpdateAgent,
  canDeleteAgent,
  canDuplicateAgent,
  organizationEnabled = true,
  defaultAgentActions,
  mcpBySlug,
  workflows,
  slackPlacements,
}: {
  item: AgentDirectoryItem
  selection?: React.ReactNode
  mcpBySlug: McpIntegrationsBySlug
  workflows: AgentWorkflowRef[]
  slackPlacements: SlackPlacement[]
  onOpenPreset: (presetId: string) => void
  onOpenFolder: (path: string) => void
  setSelectedItem: (item: AgentDirectoryItem) => void
  setActiveDialog: (dialog: AgentActiveDialog | null) => void
  availableTags?: AgentTagRead[]
  areTagsLoading?: boolean
  onDuplicate?: (item: AgentPresetDirectoryItem) => void
  duplicateDisabled?: boolean
  canUpdateAgent: boolean
  canDeleteAgent: boolean
  canDuplicateAgent: boolean
  organizationEnabled?: boolean
  defaultAgentActions: DefaultAgentActions
}) {
  const [isContextMenuOpen, setIsContextMenuOpen] = useState(false)

  if (item.type === "folder") {
    const itemCountLabel = item.num_agents === 1 ? "agent" : "agents"

    return (
      <RowMenuTarget onOpenChange={setIsContextMenuOpen}>
        <div
          className={cn(
            "group/item flex items-center gap-2 px-3 py-2 transition-colors hover:bg-muted/50",
            PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
            isContextMenuOpen && "bg-muted/70"
          )}
        >
          {selection}
          <button
            type="button"
            onClick={() => onOpenFolder(item.path)}
            className="flex min-w-0 flex-1 items-center gap-3 bg-transparent p-0 text-left"
          >
            <FolderIcon className="size-4 shrink-0 text-foreground" />
            <div className="flex min-w-0 flex-1 items-center gap-3">
              <span className={ROW_NAME_COLUMN_CLASS}>{item.name}</span>
              <div className="ml-auto flex shrink-0 items-center gap-1">
                <Badge
                  variant="secondary"
                  className="h-5 px-2 text-[10px] font-normal"
                >
                  <BoxIcon className="mr-1 size-3" />
                  {item.num_agents} {itemCountLabel}
                </Badge>
                <RowTimestamps
                  className="ml-1"
                  createdAt={item.created_at}
                  updatedAt={item.updated_at}
                />
              </div>
            </div>
          </button>
          <RowMenu onOpenChange={setIsContextMenuOpen}>
            <RowMenuButton className="shrink-0 opacity-0 group-hover/item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
            <RowMenuContent className="w-48">
              <AgentFolderContextActions
                item={item}
                setActiveDialog={setActiveDialog}
                setSelectedItem={setSelectedItem}
                canUpdateAgent={canUpdateAgent}
                canDeleteAgent={canDeleteAgent}
              />
            </RowMenuContent>
          </RowMenu>
        </div>
      </RowMenuTarget>
    )
  }

  // Preset row
  return (
    <RowMenuTarget onOpenChange={setIsContextMenuOpen}>
      <div
        className={cn(
          "group/item group/row flex items-center gap-2 px-3 py-2 transition-colors hover:bg-muted/50",
          PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
          isContextMenuOpen && "bg-muted/70"
        )}
      >
        {selection}
        <button
          type="button"
          onClick={() => onOpenPreset(item.id)}
          className="flex min-w-0 flex-1 items-center gap-3 bg-transparent p-0 text-left"
        >
          <MousePointerClickIcon className="size-4 shrink-0 text-primary" />
          <div className="flex min-w-0 flex-1 items-center gap-3">
            <span className={ROW_NAME_COLUMN_CLASS}>{item.name}</span>
            <ManagedResourceStatus
              resourceType="agent_preset"
              id={item.id}
              name={item.slug}
            />
            <AgentToolSources
              summary={item.tool_summary}
              mcpBySlug={mcpBySlug}
            />
            <div className="ml-auto flex shrink-0 items-center gap-2">
              <AgentSlackBadges placements={slackPlacements} />
              <AgentWorkflowBadges workflows={workflows} />
              <div className="flex shrink-0 items-center gap-1">
                {item.inherit_default_model ? (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Badge
                        variant="secondary"
                        className="h-5 shrink-0 gap-1 px-2 text-[10px] font-normal"
                      >
                        Workspace default
                      </Badge>
                    </TooltipTrigger>
                    <TooltipContent>
                      Uses the workspace default model
                    </TooltipContent>
                  </Tooltip>
                ) : item.model_name && item.model_provider ? (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Badge
                        variant="secondary"
                        className="h-5 shrink-0 gap-1 px-2 text-[10px] font-normal"
                      >
                        <ProviderIcon
                          providerId={getModelProviderIconId(
                            item.model_provider
                          )}
                          className="size-3 rounded-none bg-transparent p-0 [&>svg]:size-full [&>svg]:rounded-none [&>svg]:bg-transparent"
                        />
                        {item.model_name}
                      </Badge>
                    </TooltipTrigger>
                    <TooltipContent>{item.model_provider}</TooltipContent>
                  </Tooltip>
                ) : null}
                {defaultAgentActions.presetId === item.id ? (
                  <Badge
                    variant="outline"
                    className="h-5 gap-1 px-2 text-[10px] font-normal"
                  >
                    <StarIcon className="size-3" />
                    Default
                  </Badge>
                ) : null}
              </div>
              {organizationEnabled ? (
                <AgentPresetTagPills tags={item.tags} />
              ) : null}
              <RowTimestamps
                createdAt={item.created_at}
                updatedAt={item.updated_at}
              />
            </div>
          </div>
        </button>
        <BuiltinReadinessBadge resourceType="agent_preset" id={item.id} />
        <RowMenu onOpenChange={setIsContextMenuOpen}>
          <RowMenuButton className="shrink-0 opacity-0 group-hover/item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
          <RowMenuContent className="w-52">
            <AgentPresetContextActions
              item={item}
              setActiveDialog={setActiveDialog}
              setSelectedItem={setSelectedItem}
              availableTags={availableTags}
              areTagsLoading={areTagsLoading}
              onDuplicate={onDuplicate}
              duplicateDisabled={duplicateDisabled}
              canUpdateAgent={canUpdateAgent}
              canDeleteAgent={canDeleteAgent}
              canDuplicateAgent={canDuplicateAgent}
              organizationEnabled={organizationEnabled}
              defaultAgentActions={defaultAgentActions}
            />
          </RowMenuContent>
        </RowMenu>
      </div>
    </RowMenuTarget>
  )
}

// -- Header ------------------------------------------------------------------

const SORT_FIELD_OPTIONS: Array<ListSortFieldOption<AgentsSortField>> = [
  { value: "updated_at", label: "Updated", icon: Clock3 },
  { value: "created_at", label: "Created", icon: Calendar },
  { value: "name", label: "Name", icon: Type },
]

function AgentsCatalogHeader({
  selection,
  searchQuery,
  onSearchChange,
  sortBy,
  onSortByChange,
  view,
  onViewChange,
  totalCount,
  viewSwitchEnabled = true,
  defaultAgentId,
  filters,
  onFiltersChange,
  mcpOptions,
  mcpEmptyMessage,
  workflowOptions,
  workflowEmptyMessage,
}: {
  selection?: PageFilterBarProps["selection"]
  filters: AgentCatalogFilters
  onFiltersChange: (filters: AgentCatalogFilters) => void
  mcpOptions: FilterOption[]
  mcpEmptyMessage: string
  /** Null hides the filter, e.g. without workflow read access. */
  workflowOptions: FilterOption[] | null
  workflowEmptyMessage: string
  searchQuery: string
  onSearchChange: (query: string) => void
  sortBy: AgentsSortValue
  onSortByChange: (sort: AgentsSortValue) => void
  view: AgentsViewMode
  onViewChange: (view: AgentsViewMode) => void
  totalCount: number
  viewSwitchEnabled?: boolean
  defaultAgentId?: string | null
}) {
  const hasFilters =
    searchQuery.trim().length > 0 ||
    sortBy.field !== DEFAULT_AGENT_SORT.field ||
    sortBy.direction !== DEFAULT_AGENT_SORT.direction ||
    filters.mcpSlugs.length > 0 ||
    filters.workflowIds.length > 0

  const handleReset = () => {
    onSearchChange("")
    onSortByChange(DEFAULT_AGENT_SORT)
    onFiltersChange({
      mcpSlugs: [],
      workflowIds: [],
    })
  }

  const hasFilterChips =
    filters.mcpSlugs.length > 0 || filters.workflowIds.length > 0

  const agentFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "mcp",
      label: "MCP servers",
      icon: <Sparkles className="size-3.5 text-muted-foreground" />,
      options: mcpOptions,
      value: filters.mcpSlugs,
      emptyMessage: mcpEmptyMessage,
      onChange: (mcpSlugs) =>
        onFiltersChange({
          ...filters,
          mcpSlugs,
          ...(mcpSlugs.length === 0 ? { mcpMode: "include" } : {}),
        }),
    },
    ...(workflowOptions
      ? [
          {
            kind: "multi" as const,
            key: "workflow",
            label: "Workflows",
            icon: <WorkflowIcon className="size-3.5 text-muted-foreground" />,
            options: workflowOptions,
            value: filters.workflowIds,
            emptyMessage: workflowEmptyMessage,
            onChange: (workflowIds: string[]) =>
              onFiltersChange({
                ...filters,
                workflowIds,
                ...(workflowIds.length === 0
                  ? { workflowMode: "include" }
                  : {}),
              }),
          },
        ]
      : []),
  ]

  return (
    <div className="shrink-0">
      <PageToolbar
        actions={
          <ListCount
            count={totalCount}
            label={totalCount === 1 ? "agent" : "agents"}
          />
        }
      >
        <ListHeaderSearch
          placeholder="Search agents..."
          value={searchQuery}
          onChange={(e) => onSearchChange(e.target.value)}
        />
      </PageToolbar>

      <PageFilterBar
        selection={selection}
        className="flex-nowrap items-start"
        trailing={
          <>
            {defaultAgentId ? (
              <WorkspaceDefaultAgentBadge
                presetId={defaultAgentId}
                organizationEnabled={viewSwitchEnabled}
              />
            ) : null}
            <ListSortSelect
              value={sortBy}
              onChange={onSortByChange}
              options={SORT_FIELD_OPTIONS}
            />
            {hasFilters ? <FilterResetButton onReset={handleReset} /> : null}
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Agent filters</legend>
          {viewSwitchEnabled ? (
            <ListViewSelect value={view} onChange={onViewChange} />
          ) : null}
          {filters.mcpSlugs.length > 0 ? (
            <CaseMultiFilterChip
              label="MCP servers"
              noun="MCP server"
              icon={<Sparkles className="size-3.5 text-muted-foreground" />}
              options={mcpOptions}
              value={filters.mcpSlugs}
              onChange={(mcpSlugs) =>
                onFiltersChange({
                  ...filters,
                  mcpSlugs,
                  ...(mcpSlugs.length === 0 ? { mcpMode: "include" } : {}),
                })
              }
              mode={filters.mcpMode ?? "include"}
              onModeChange={(mcpMode) =>
                onFiltersChange({ ...filters, mcpMode })
              }
            />
          ) : null}
          {workflowOptions && filters.workflowIds.length > 0 ? (
            <CaseMultiFilterChip
              label="Workflows"
              noun="workflow"
              icon={<WorkflowIcon className="size-3.5 text-muted-foreground" />}
              options={workflowOptions}
              value={filters.workflowIds}
              onChange={(workflowIds) =>
                onFiltersChange({
                  ...filters,
                  workflowIds,
                  ...(workflowIds.length === 0
                    ? { workflowMode: "include" }
                    : {}),
                })
              }
              mode={filters.workflowMode ?? "include"}
              onModeChange={(workflowMode) =>
                onFiltersChange({ ...filters, workflowMode })
              }
            />
          ) : null}
          <CaseAddFilterMenu
            properties={agentFilterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
    </div>
  )
}

// -- Main component ----------------------------------------------------------

/** Self-contained agents catalog view used by the agents page. */
export function AgentsDashboard() {
  const router = useRouter()
  const queryClient = useQueryClient()
  const workspaceId = useWorkspaceId()
  const searchParams = useSearchParams()
  const { workspace } = useWorkspaceDetails()
  const { setDefaultAgent, isSettingDefaultAgent } =
    useSetDefaultAgent(workspaceId)
  const defaultAgentId = workspace?.default_agent_preset_id ?? null
  const defaultAgentActions: DefaultAgentActions = {
    presetId: defaultAgentId,
    canSet: useScopeCheck("workspace:update") === true,
    isPending: isSettingDefaultAgent,
    onSet: setDefaultAgent,
  }
  const canCreateAgent = useScopeCheck("agent:create") === true
  const canUpdateAgent = useScopeCheck("agent:update") === true
  const canDeleteAgent = useScopeCheck("agent:delete") === true
  const canDuplicateAgent = canCreateAgent && canUpdateAgent
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  // Folders and tags are agent add-ons; without them the catalog is a flat
  // list and no folder/tag endpoint is called, whatever the URL says.
  const organizationEnabled = hasEntitlement("agent_addons")

  const view: AgentsViewMode = organizationEnabled
    ? parseAgentsViewMode(searchParams?.get("view"))
    : "list"
  const currentPath = normalizeAgentFolderPath(searchParams?.get("path"))

  const [searchQuery, setSearchQuery] = useState("")
  const [sortBy, setSortBy] = useState<AgentsSortValue>(DEFAULT_AGENT_SORT)

  const [activeDialog, setActiveDialog] = useState<AgentActiveDialog | null>(
    null
  )
  const [selectedItem, setSelectedItem] = useState<AgentDirectoryItem | null>(
    null
  )

  const baseRoute = `/workspaces/${workspaceId}/agents`

  const buildRoute = useCallback(
    (params: URLSearchParams): string => {
      const query = params.toString()
      return query ? `${baseRoute}?${query}` : baseRoute
    },
    [baseRoute]
  )

  const replaceParams = useCallback(
    (params: URLSearchParams) => router.replace(buildRoute(params)),
    [buildRoute, router]
  )
  const { filters, setFilters, canReadWorkflows } = useAgentCatalogFilterState({
    searchParams,
    replaceParams,
  })
  const slackPlacementsByPreset = useAgentSlackPlacements(workspaceId)
  // A folder only lists its own children, so an active filter searches the
  // flat catalog to reach agents in nested folders.
  const flatCatalog = view === "list" || hasAgentCatalogFilters(filters)
  const isFiltered =
    searchQuery.trim().length > 0 || hasAgentCatalogFilters(filters)

  // Data hooks. The flat list also feeds the MCP filter options in the
  // folder view, so agents in nested folders stay selectable.
  const { presets, presetsIsLoading, presetsError } = useAgentPresets(
    workspaceId,
    { enabled: !entitlementsLoading }
  )
  const { directoryItems, directoryItemsIsLoading, directoryItemsError } =
    useAgentDirectoryItems(currentPath, workspaceId, {
      enabled: organizationEnabled && !flatCatalog,
    })

  // The preset summary names MCP integrations only by slug. Use the unfiltered
  // workspace-wide list so filtering never drops an option, plus the current
  // folder while that list loads.
  const usedMcpSlugs = useMemo(() => {
    const summaries = [
      ...(presets ?? []).map((preset) => preset.tool_summary),
      ...(directoryItems ?? []).flatMap((item) =>
        item.type === "preset" ? [item.tool_summary] : []
      ),
    ]
    return [
      ...new Set(summaries.flatMap((summary) => summary?.mcp_slugs ?? [])),
    ]
  }, [directoryItems, presets])
  // The list endpoint needs `integration:read`; without it the request 403s
  // and the slugs stay uncounted.
  const canReadIntegrations = useScopeCheck("integration:read") === true
  const mcpQuery = useListMcpIntegrations(workspaceId, undefined, {
    enabled: canReadIntegrations,
  })
  // A skipped query still returns data cached before the scope was lost.
  const mcpIntegrations = canReadIntegrations
    ? mcpQuery.mcpIntegrations
    : undefined
  let mcpEmptyMessage = "No MCP servers found."
  if (canReadIntegrations && mcpQuery.mcpIntegrationsIsLoading) {
    mcpEmptyMessage = "Loading MCP servers..."
  } else if (canReadIntegrations && mcpQuery.mcpIntegrationsError) {
    mcpEmptyMessage = "Failed to load MCP servers."
  }
  const mcpBySlug = useMemo(
    () =>
      mcpIntegrations
        ? new Map(
            mcpIntegrations.map((integration) => [
              integration.slug,
              integration,
            ])
          )
        : NO_MCP_INTEGRATIONS,
    [mcpIntegrations]
  )
  const {
    workflowsByPreset,
    mcpOptions,
    workflowOptions,
    workflowEmptyMessage,
    workflowFilterIsLoading,
    workflowFilterError,
  } = useAgentCatalogFilterOptions({
    workspaceId,
    filters,
    canReadWorkflows,
    mcpBySlug,
    usedMcpSlugs,
  })

  const { agentTags, agentTagsIsLoading } = useAgentTagCatalog(workspaceId, {
    enabled: organizationEnabled,
  })
  const { createAgentPreset, createAgentPresetIsPending } =
    useCreateAgentPreset(workspaceId)
  const { moveAgentPreset } = useMoveAgentPreset(workspaceId)
  const { folders, foldersIsLoading } = useAgentFolders(workspaceId, {
    enabled: organizationEnabled && flatCatalog,
  })
  const folderPathById = useMemo(
    () => new Map((folders ?? []).map((folder) => [folder.id, folder.path])),
    [folders]
  )

  const handleDuplicatePreset = useCallback(
    async (item: AgentPresetDirectoryItem) => {
      try {
        const [fullPreset, allPresets] = await Promise.all([
          queryClient.fetchQuery({
            queryKey: ["agent-preset", workspaceId, item.id],
            queryFn: async () =>
              await agentPresetsGetAgentPreset({
                workspaceId,
                presetId: item.id,
              }),
          }),
          presets
            ? Promise.resolve(presets)
            : queryClient.fetchQuery({
                queryKey: ["agent-presets", workspaceId],
                queryFn: async () =>
                  await agentPresetsListAgentPresets({ workspaceId }),
              }),
        ])

        const existingSlugs = allPresets
          .map((preset) => preset.slug)
          .filter((slug): slug is string => typeof slug === "string")
        const payload = buildDuplicateAgentPresetPayload(
          fullPreset,
          existingSlugs
        )
        const created = await createAgentPreset(payload)
        if (organizationEnabled) {
          let targetFolderPath: string | undefined = "/"
          if (!flatCatalog) {
            targetFolderPath = currentPath
          } else if (item.folder_id) {
            targetFolderPath = folderPathById.get(item.folder_id)
          }

          if (targetFolderPath === undefined) {
            throw new Error("Source agent folder is not loaded yet")
          }

          try {
            await moveAgentPreset({
              presetId: created.id,
              folder_path: targetFolderPath,
            })
          } catch {
            // Move hook already toasts; continue to open the duplicated preset.
          }
        }
        router.push(`/workspaces/${workspaceId}/agents/${created.id}`)
      } catch (error) {
        console.error("Failed to duplicate agent preset:", error)
        toast({
          title: "Error",
          description: "Could not duplicate agent. Please try again.",
          variant: "destructive",
        })
      }
    },
    [
      createAgentPreset,
      currentPath,
      flatCatalog,
      folderPathById,
      moveAgentPreset,
      organizationEnabled,
      presets,
      queryClient,
      router,
      workspaceId,
    ]
  )

  const handleViewChange = useCallback(
    (nextView: AgentsViewMode) => {
      const nextParams = new URLSearchParams(searchParams?.toString() ?? "")
      nextParams.set("view", nextView)
      if (nextView === "list") {
        nextParams.delete("path")
      } else if (!nextParams.has("path")) {
        nextParams.set("path", "/")
      }
      router.replace(buildRoute(nextParams))
    },
    [buildRoute, router, searchParams]
  )

  const handleOpenFolder = useCallback(
    (path: string) => {
      const nextParams = new URLSearchParams(searchParams?.toString() ?? "")
      nextParams.set("view", "folders")
      nextParams.set("path", normalizeAgentFolderPath(path))
      router.push(buildRoute(nextParams))
    },
    [buildRoute, router, searchParams]
  )

  const handleOpenPreset = useCallback(
    (presetId: string) => {
      router.push(`/workspaces/${workspaceId}/agents/${presetId}`)
    },
    [router, workspaceId]
  )

  // Filtering and sorting
  const normalizedSearch = useMemo(
    () => searchQuery.trim().toLowerCase(),
    [searchQuery]
  )

  const matchesSearch = useCallback(
    (item: AgentDirectoryItem): boolean => {
      if (!normalizedSearch) return true
      const searchable =
        item.type === "folder"
          ? `${item.name} ${item.path}`
          : `${item.name} ${item.slug ?? ""} ${item.id}`
      return searchable.toLowerCase().includes(normalizedSearch)
    },
    [normalizedSearch]
  )

  const matchesQuery = useCallback(
    (item: AgentDirectoryItem): boolean =>
      matchesSearch(item) &&
      matchesAgentCatalogFilters(item, filters, workflowsByPreset),
    [filters, matchesSearch, workflowsByPreset]
  )

  // Folder view items
  const sortedDirectoryItems = useMemo(() => {
    const filtered = (directoryItems ?? []).filter(matchesQuery)
    return [...filtered].sort((a, b) => compareAgentItemsBySort(a, b, sortBy))
  }, [directoryItems, matchesQuery, sortBy])

  // List view items — convert presets to directory items
  const sortedListItems = useMemo(() => {
    const items: AgentDirectoryItem[] = (presets ?? []).map(
      (preset): AgentPresetDirectoryItem => ({
        type: "preset",
        id: preset.id,
        name: preset.name,
        slug: preset.slug,
        description: preset.description,
        use_in_chat: preset.use_in_chat,
        inherit_default_model: preset.inherit_default_model,
        model_provider: preset.model_provider,
        model_name: preset.model_name,
        tool_summary: preset.tool_summary,
        folder_id: preset.folder_id ?? null,
        tags: preset.tags ?? [],
        created_at: preset.created_at,
        updated_at: preset.updated_at,
      })
    )
    const filtered = items.filter(matchesQuery)
    return [...filtered].sort((a, b) => compareAgentItemsBySort(a, b, sortBy))
  }, [presets, matchesQuery, sortBy])

  const visibleItems = flatCatalog ? sortedListItems : sortedDirectoryItems
  const agentCount = flatCatalog
    ? sortedListItems.length
    : sortedDirectoryItems.reduce(
        (total, item) => total + (item.type === "folder" ? item.num_agents : 1),
        0
      )
  const isLoading =
    entitlementsLoading ||
    workflowFilterIsLoading ||
    (flatCatalog ? presetsIsLoading : directoryItemsIsLoading)
  const error =
    (flatCatalog ? presetsError : directoryItemsError) ?? workflowFilterError
  const { isManaged, isLoading: managedLoading } = useManagedResources()
  const { deleteAgentPreset } = useDeleteAgentPreset(workspaceId)
  const bulk = useBulkDeleteSelection({
    noun: "agent",
    eligibleIds:
      canDeleteAgent && !managedLoading
        ? visibleItems.flatMap((item) =>
            item.type === "preset" && !isManaged("agent_preset", item.id)
              ? [item.id]
              : []
          )
        : [],
    remove: (presetId) => deleteAgentPreset({ presetId }),
  })

  return (
    <TooltipProvider>
      <div className="flex size-full flex-col overflow-hidden">
        <AgentsCatalogHeader
          selection={bulk.toolbar}
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          sortBy={sortBy}
          onSortByChange={setSortBy}
          view={view}
          onViewChange={handleViewChange}
          totalCount={agentCount}
          viewSwitchEnabled={organizationEnabled}
          defaultAgentId={defaultAgentId}
          filters={filters}
          onFiltersChange={setFilters}
          mcpOptions={mcpOptions}
          mcpEmptyMessage={mcpEmptyMessage}
          workflowOptions={workflowOptions}
          workflowEmptyMessage={workflowEmptyMessage}
        />

        {bulk.dialog}
        <div className="min-h-0 flex-1 overflow-auto">
          {isLoading ? (
            <div className="flex h-full items-center justify-center">
              <CenteredSpinner />
            </div>
          ) : error ? (
            <div className="flex h-full items-center justify-center px-6">
              <span className="text-sm text-destructive">
                Failed to load agents.
              </span>
            </div>
          ) : visibleItems.length === 0 ? (
            <div className="flex h-full p-6">
              <Empty>
                <EmptyHeader>
                  <EmptyMedia variant="icon">
                    <MousePointerClickIcon className="size-5 text-muted-foreground/60" />
                  </EmptyMedia>
                  <EmptyTitle>
                    {isFiltered ? "No agents found" : "No agents yet"}
                  </EmptyTitle>
                  <EmptyDescription>
                    {isFiltered
                      ? "No agents found matching your criteria."
                      : "Create an agent to run tasks with tools and skills."}
                  </EmptyDescription>
                </EmptyHeader>
              </Empty>
            </div>
          ) : (
            <div className="divide-y">
              {visibleItems.map((item) => (
                <AgentCatalogRow
                  key={`${item.type}-${item.id}`}
                  item={item}
                  selection={bulk.rowCheckbox(
                    item.type === "preset" ? item.id : null,
                    item.name
                  )}
                  mcpBySlug={mcpBySlug}
                  workflows={workflowsByPreset.get(item.id) ?? NO_WORKFLOWS}
                  slackPlacements={
                    slackPlacementsByPreset.get(item.id) ?? NO_SLACK_PLACEMENTS
                  }
                  onOpenPreset={handleOpenPreset}
                  onOpenFolder={handleOpenFolder}
                  setSelectedItem={setSelectedItem}
                  setActiveDialog={setActiveDialog}
                  availableTags={agentTags}
                  areTagsLoading={agentTagsIsLoading}
                  onDuplicate={handleDuplicatePreset}
                  canUpdateAgent={canUpdateAgent}
                  canDeleteAgent={canDeleteAgent}
                  canDuplicateAgent={canDuplicateAgent}
                  organizationEnabled={organizationEnabled}
                  defaultAgentActions={defaultAgentActions}
                  duplicateDisabled={
                    createAgentPresetIsPending ||
                    (organizationEnabled &&
                      item.type === "preset" &&
                      flatCatalog &&
                      item.folder_id != null &&
                      (foldersIsLoading || !folderPathById.has(item.folder_id)))
                  }
                />
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Dialogs. Closing only clears the active dialog; the selection is
          kept so the dialog stays mounted through its exit animation and is
          always replaced before the next open. */}
      {organizationEnabled ? (
        <>
          <AgentFolderCreateDialog
            open={activeDialog === AgentActiveDialog.FolderCreate}
            onOpenChange={(isOpen) => {
              if (!isOpen) setActiveDialog(null)
            }}
            currentPath={currentPath}
          />
          {selectedItem?.type === "folder" ? (
            <AgentFolderRenameDialog
              open={activeDialog === AgentActiveDialog.FolderRename}
              onOpenChange={(isOpen) => {
                if (!isOpen) setActiveDialog(null)
              }}
              folder={selectedItem}
            />
          ) : null}
          {selectedItem?.type === "preset" ? (
            <AgentPresetMoveDialog
              open={activeDialog === AgentActiveDialog.PresetMove}
              onOpenChange={(isOpen) => {
                if (!isOpen) setActiveDialog(null)
              }}
              preset={selectedItem}
            />
          ) : null}
        </>
      ) : null}
      {selectedItem ? (
        <AgentItemDeleteDialog
          open={activeDialog === AgentActiveDialog.Delete}
          onOpenChange={(isOpen) => {
            if (!isOpen) setActiveDialog(null)
          }}
          item={selectedItem}
        />
      ) : null}
    </TooltipProvider>
  )
}
