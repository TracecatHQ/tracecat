"use client"

import { format } from "date-fns"
import {
  AnvilIcon,
  CheckCircle2Icon,
  CirclePauseIcon,
  FlaskConicalIcon,
  LayersIcon,
  LoaderCircleIcon,
  MessageSquareIcon,
  Trash2Icon,
  WorkflowIcon,
  XCircleIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type { AgentSessionStatusGroup, SessionChannelThread } from "@/client"
import { SlackChannelBadge } from "@/components/agents/agent-slack-badges"
import { ListEmptyState } from "@/components/list-empty-state"
import { PAGE_LIST_ROW_TRAILING_GUTTER_CLASS } from "@/components/page-toolbar"
import {
  getTriggerKindIcon,
  getTriggerOriginHref,
} from "@/components/triggers/trigger-kind-icons"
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
import { Badge, badgeVariants } from "@/components/ui/badge"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import UserAvatar from "@/components/user-avatar"
import { useChannelThreadChannel } from "@/hooks/use-agent-channel-bots"
import type { SessionListItem } from "@/lib/agents"
import { getDisplayName as getUserDisplayName } from "@/lib/auth"
import { parseExecutionId } from "@/lib/event-history"
import type { SessionColumnId } from "@/lib/sessions"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Where a session was started from, as shown in the Source column. */
export type SourceType = "workflow" | "case" | "chat" | "test" | "assistant"

interface SourceConfig {
  label: string
  icon: React.ComponentType<{ className?: string }>
}

/** Label and icon of each session source. */
export const SOURCE_CONFIGS: Record<SourceType, SourceConfig> = {
  workflow: {
    label: "Workflow",
    icon: WorkflowIcon,
  },
  case: {
    label: "Case",
    icon: LayersIcon,
  },
  chat: {
    label: "Chat",
    icon: MessageSquareIcon,
  },
  test: {
    label: "Test",
    icon: FlaskConicalIcon,
  },
  assistant: {
    label: "Build",
    icon: AnvilIcon,
  },
}

interface StatusGroupConfig {
  label: string
  icon: React.ComponentType<{ className?: string }>
  iconColor: string
}

/** Label, icon, and color of each session display status. */
export const SESSION_STATUS_CONFIG: Record<
  AgentSessionStatusGroup,
  StatusGroupConfig
> = {
  approval_required: {
    label: "Approval required",
    icon: CirclePauseIcon,
    iconColor: "text-primary",
  },
  running: {
    label: "In progress",
    icon: LoaderCircleIcon,
    iconColor: "text-muted-foreground",
  },
  error: {
    label: "Error",
    icon: XCircleIcon,
    iconColor: "text-red-600",
  },
  completed: {
    label: "Completed",
    icon: CheckCircle2Icon,
    iconColor: "text-green-600",
  },
}

const COLUMN_LABELS: Record<SessionColumnId, string> = {
  source: "Source",
  workflow: "Workflow",
  created_by: "Created by",
  created_at: "Created",
  updated_at: "Updated",
}

const COLUMN_WIDTH_REM: Record<SessionColumnId, number> = {
  source: 11,
  workflow: 11,
  created_by: 10,
  created_at: 8,
  updated_at: 8,
}

// The title column keeps a min width so it cannot be crushed to nothing. With
// the fixed columns this gives the grid a natural minimum width, which the
// outer wrapper scrolls horizontally once the side pane narrows the inset.
function gridStyle(
  columns: SessionColumnId[],
  showActions: boolean,
  showSelection = false
) {
  const tracks = [
    ...(showSelection ? ["1.75rem"] : []),
    `minmax(${showSelection ? 13.75 : 14.25}rem,1fr)`,
    ...columns.map((column) => `${COLUMN_WIDTH_REM[column]}rem`),
    ...(showActions ? ["2rem"] : []),
  ]
  const minWidthRem =
    15.75 +
    columns.reduce((sum, column) => sum + COLUMN_WIDTH_REM[column], 0) +
    (showActions ? 2 : 0) +
    (showSelection ? 1.25 : 0) +
    (tracks.length - 1) * 0.5
  return {
    gridTemplateColumns: tracks.join(" "),
    minWidth: `${minWidthRem}rem`,
  }
}

/** Map a session entity type to the source shown in the list. */
export function getSourceType(entityType: string): SourceType {
  switch (entityType) {
    case "workflow":
      return "workflow"
    case "case":
      return "case"
    case "agent_preset":
      return "test"
    case "agent_preset_builder":
      return "assistant"
    // Workspace chat, approval continuations, and channel threads are all chats;
    // the default covers any future entity type.
    case "copilot":
    case "approval":
    case "external_channel":
      return "chat"
    default:
      return "chat"
  }
}

function getDisplayName(session: SessionListItem): string {
  // A channel thread a workflow started keeps its own title.
  if (session.entity_type !== "workflow") {
    return session.title
  }
  return (
    session.parent_workflow?.alias ||
    session.parent_workflow?.title ||
    session.title
  )
}

/** Non-sortable column header. Used for columns with no server-side order. */
function PlainHead({
  label,
  className,
}: {
  label: string
  className?: string
}) {
  return (
    <span
      className={cn("text-xs font-medium text-muted-foreground", className)}
    >
      {label}
    </span>
  )
}

function formatTimestamp(date: Date): string {
  const now = new Date()
  if (date.getFullYear() === now.getFullYear()) {
    return format(date, "MMM d, HH:mm")
  }
  return format(date, "MMM d, yyyy")
}

function TimestampCell({ value, label }: { value: string; label: string }) {
  const date = new Date(value)
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="text-xs text-muted-foreground">
            {formatTimestamp(date)}
          </span>
        </TooltipTrigger>
        <TooltipContent>
          {label}: {date.toLocaleString()}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

/** The Slack channel a session's thread is in; nothing until its name is known. */
function ThreadChannelBadge({
  channelThread,
}: {
  channelThread: SessionChannelThread
}) {
  const workspaceId = useWorkspaceId()
  const channel = useChannelThreadChannel(workspaceId, channelThread)
  if (channelThread.provider !== "slack" || !channel) return null
  // Capped at half the title cell so the title keeps room at the grid's min width.
  if (!channelThread.thread_url) {
    return (
      <SlackChannelBadge
        channel={channel}
        className="max-w-[min(160px,50%)] shrink-0"
      />
    )
  }
  return (
    <a
      href={channelThread.thread_url}
      target="_blank"
      rel="noopener noreferrer"
      title="Open thread in Slack"
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
      className="flex min-w-0 max-w-[min(160px,50%)] shrink-0 rounded-md"
    >
      <SlackChannelBadge
        channel={channel}
        className="max-w-full hover:bg-muted-foreground/20"
      />
    </a>
  )
}

/** The colored icon for a session's display status. */
export function SessionStatusIcon({
  status,
  className,
}: {
  status: AgentSessionStatusGroup
  className?: string
}) {
  const config = SESSION_STATUS_CONFIG[status]
  const Icon = config.icon
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            role="img"
            aria-label={config.label}
            className="flex size-5 shrink-0 items-center justify-center"
          >
            <Icon
              className={cn(
                "size-4",
                config.iconColor,
                status === "running" && "animate-spin",
                className
              )}
            />
          </span>
        </TooltipTrigger>
        <TooltipContent>{config.label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

/** Path to the run that started a session, or to its workflow when no run is recorded. */
function getWorkflowHref(
  workspaceId: string,
  workflow: NonNullable<SessionListItem["parent_workflow"]>
): string {
  const workflowPath = `/workspaces/${workspaceId}/workflows/${workflow.id}`
  if (!workflow.wf_exec_id) {
    return workflowPath
  }
  try {
    // The run page rebuilds the execution ID from both URL segments, so the
    // workflow segment must be the one the execution ID carries.
    const [runWorkflowId, executionSuffix] = parseExecutionId(
      workflow.wf_exec_id
    )
    return `/workspaces/${workspaceId}/workflows/${runWorkflowId}/executions/${executionSuffix}`
  } catch {
    return workflowPath
  }
}

function SourceCell({ session }: { session: SessionListItem }) {
  const workspaceId = useWorkspaceId()
  const trigger = session.trigger
  if (trigger) {
    const TriggerIcon = getTriggerKindIcon(trigger.kind)
    if (trigger.id && trigger.name) {
      const href = getTriggerOriginHref(workspaceId, trigger.id, trigger.kind)
      const content = (
        <>
          <TriggerIcon className="size-3 shrink-0" />
          <span className="shrink-0">Trigger</span>
          <span className="shrink-0 text-muted-foreground" aria-hidden="true">
            ·
          </span>
          <span className="truncate">{trigger.name}</span>
        </>
      )
      return (
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              {href ? (
                <Link
                  href={href}
                  onClick={(e) => e.stopPropagation()}
                  onKeyDown={(e) => e.stopPropagation()}
                  className={cn(
                    badgeVariants({ variant: "secondary" }),
                    "h-5 w-fit min-w-0 max-w-full gap-1 px-1.5 py-0 text-[10px] font-normal hover:bg-muted-foreground/20"
                  )}
                >
                  {content}
                </Link>
              ) : (
                <Badge
                  variant="secondary"
                  className="h-5 w-fit min-w-0 max-w-full gap-1 px-1.5 py-0 text-[10px] font-normal"
                >
                  {content}
                </Badge>
              )}
            </TooltipTrigger>
            <TooltipContent>Trigger · {trigger.name}</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      )
    }
    return (
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>
            <Badge
              variant="secondary"
              className="h-5 w-fit gap-1 px-1.5 py-0 text-[10px] font-normal"
            >
              <TriggerIcon className="size-3 shrink-0" />
              Trigger
            </Badge>
          </TooltipTrigger>
          <TooltipContent>Started by a trigger</TooltipContent>
        </Tooltip>
      </TooltipProvider>
    )
  }

  const sourceConfig = SOURCE_CONFIGS[getSourceType(session.entity_type)]
  const SourceIcon = sourceConfig.icon
  return (
    <Badge
      variant="secondary"
      className="h-5 w-fit gap-1 px-1.5 py-0 text-[10px] font-normal"
    >
      <SourceIcon className="size-3 shrink-0" />
      {sourceConfig.label}
    </Badge>
  )
}

function WorkflowCell({ session }: { session: SessionListItem }) {
  const workspaceId = useWorkspaceId()
  const workflow = session.parent_workflow
  if (!workflow) {
    return <span className="text-xs text-muted-foreground">—</span>
  }
  const label = workflow.alias || workflow.title
  return (
    <Link
      href={getWorkflowHref(workspaceId, workflow)}
      title={workflow.wf_exec_id ? `Open run of ${label}` : `Open ${label}`}
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
      className={cn(
        badgeVariants({ variant: "secondary" }),
        "h-5 w-fit max-w-full gap-1 px-1.5 py-0 text-[10px] font-normal hover:bg-muted-foreground/20"
      )}
    >
      <WorkflowIcon className="size-3 shrink-0" />
      <span className="truncate">{label}</span>
    </Link>
  )
}

interface SessionRowProps {
  session: SessionListItem
  columns: SessionColumnId[]
  isSelected: boolean
  isDeleting: boolean
  showActions: boolean
  showSelection?: boolean
  selection?: React.ReactNode
  onSelect: (id: string) => void
  onRequestDelete?: (id: string) => void
}

function SessionRow({
  session,
  columns,
  isSelected,
  isDeleting,
  showActions,
  showSelection,
  selection,
  onSelect,
  onRequestDelete,
}: SessionRowProps) {
  function renderCell(column: SessionColumnId) {
    switch (column) {
      case "source":
        return <SourceCell key={column} session={session} />
      case "workflow":
        return <WorkflowCell key={column} session={session} />
      case "created_by":
        return (
          <div key={column} className="flex min-w-0 items-center gap-1.5">
            {session.created_by ? (
              <>
                <UserAvatar
                  email={session.created_by.email}
                  firstName={session.created_by.first_name}
                  className="size-5 shrink-0"
                  fallbackClassName="text-[9px]"
                />
                <span className="truncate text-xs text-muted-foreground">
                  {getUserDisplayName(session.created_by)}
                </span>
              </>
            ) : (
              <span className="text-xs text-muted-foreground">—</span>
            )}
          </div>
        )
      case "created_at":
        return (
          <TimestampCell
            key={column}
            value={session.created_at}
            label="Created"
          />
        )
      case "updated_at":
        return (
          <TimestampCell
            key={column}
            value={session.updated_at}
            label="Updated"
          />
        )
    }
  }

  return (
    <RowMenuTarget>
      <div
        onClick={() => onSelect(session.id)}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) {
            return
          }
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault()
            onSelect(session.id)
          }
        }}
        role="button"
        tabIndex={0}
        data-status={session.statusGroup}
        style={gridStyle(columns, showActions, showSelection)}
        className={cn(
          "group/row grid cursor-pointer items-center gap-2 border-b border-border/50 py-2 pl-3 transition-colors",
          PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
          "hover:bg-muted/50",
          isSelected && "bg-muted hover:bg-muted"
        )}
      >
        {showSelection && <div>{selection}</div>}
        <div className="flex min-w-0 items-center gap-2">
          <span
            className={cn(
              "flex shrink-0 items-center justify-center",
              showSelection ? "w-5" : "w-7"
            )}
          >
            <SessionStatusIcon status={session.statusGroup} />
          </span>
          <span className="truncate text-xs">{getDisplayName(session)}</span>
          {session.channelThread ? (
            <ThreadChannelBadge channelThread={session.channelThread} />
          ) : null}
        </div>
        {columns.map(renderCell)}
        {showActions && (
          <div className="flex justify-end">
            {onRequestDelete && session.pendingApprovalCount > 0 && (
              <RowMenu>
                <RowMenuButton className="opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
                <RowMenuContent>
                  <RowMenuItem
                    disabled={isDeleting}
                    className="text-destructive focus:text-destructive"
                    onSelect={() => onRequestDelete(session.id)}
                  >
                    <Trash2Icon className="mr-2 size-3.5" />
                    Delete approval
                  </RowMenuItem>
                </RowMenuContent>
              </RowMenu>
            )}
          </div>
        )}
      </div>
    </RowMenuTarget>
  )
}

interface SessionsTableProps {
  sessions: SessionListItem[]
  /** Optional columns to show after the title, in display order. */
  columns: SessionColumnId[]
  selectedId: string | null
  deletingId: string | null
  hasMore: boolean
  isLoadingMore: boolean
  onLoadMore: () => void
  onSelect: (id: string) => void
  onDelete?: (id: string) => void
  renderSelection?: (session: SessionListItem) => React.ReactNode
}

/**
 * One flat list of sessions in the order the server returned them, each with
 * a colored status icon.
 *
 * Sorting and filtering happen server-side, so the order holds across every
 * page, not just the rows already loaded. Rows open the session's side pane;
 * sessions waiting on an approval can be dismissed inline.
 */
export function SessionsTable({
  sessions,
  columns,
  selectedId,
  deletingId,
  hasMore,
  isLoadingMore,
  onLoadMore,
  onSelect,
  onDelete,
  renderSelection,
}: SessionsTableProps) {
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const showActions = Boolean(onDelete)
  const style = gridStyle(columns, showActions, Boolean(renderSelection))

  return (
    // Horizontal scroll lives on the outer column so the header and the
    // vertically scrolling body move together.
    <div className="flex h-full flex-col overflow-x-auto">
      <div
        style={style}
        className={cn(
          "grid h-9 shrink-0 items-center gap-2 border-b pl-3",
          PAGE_LIST_ROW_TRAILING_GUTTER_CLASS
        )}
      >
        {renderSelection && <span />}
        <PlainHead
          label="Title"
          className={renderSelection ? "pl-0.5" : "pl-1.5"}
        />
        {columns.map((column) => (
          <PlainHead key={column} label={COLUMN_LABELS[column]} />
        ))}
        {showActions && <span />}
      </div>

      <ScrollArea
        className="min-h-0 flex-1"
        style={{ minWidth: style.minWidth }}
      >
        {sessions.length === 0 && (
          <ListEmptyState
            icon={MessageSquareIcon}
            title="No sessions found"
            description="Sessions that match your search and filters show up here."
          />
        )}
        {sessions.map((session) => (
          <SessionRow
            key={session.id}
            session={session}
            columns={columns}
            isSelected={selectedId === session.id}
            isDeleting={deletingId === session.id}
            showActions={showActions}
            showSelection={Boolean(renderSelection)}
            selection={renderSelection?.(session)}
            onSelect={onSelect}
            onRequestDelete={
              onDelete && session.statusGroup === "approval_required"
                ? setConfirmDeleteId
                : undefined
            }
          />
        ))}
        {hasMore && (
          <button
            type="button"
            onClick={onLoadMore}
            disabled={isLoadingMore}
            className={cn(
              "flex w-full items-center justify-center gap-1.5 border-b border-border/50 py-2 text-xs text-muted-foreground transition-colors",
              "hover:bg-muted/50 hover:text-foreground",
              isLoadingMore && "cursor-not-allowed opacity-50"
            )}
          >
            {isLoadingMore ? (
              <>
                <LoaderCircleIcon className="size-3.5 animate-spin" />
                Loading…
              </>
            ) : (
              "Show more"
            )}
          </button>
        )}
      </ScrollArea>

      <AlertDialog
        open={confirmDeleteId !== null}
        onOpenChange={(open) => {
          if (!open) {
            setConfirmDeleteId(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete approval</AlertDialogTitle>
            <AlertDialogDescription>
              This will deny all pending tool calls and remove this approval
              from the sessions list.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (confirmDeleteId) {
                  onDelete?.(confirmDeleteId)
                }
                setConfirmDeleteId(null)
              }}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
