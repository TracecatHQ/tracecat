"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import type { Editor } from "@tiptap/react"
import {
  AlertCircle,
  ArrowUpIcon,
  ChevronRight,
  CircleCheckIcon,
  ClockIcon,
  LinkIcon,
  MessageSquare,
  MoreHorizontal,
  MousePointerClickIcon,
  PencilIcon,
  Trash2Icon,
  WorkflowIcon,
  X,
  XCircleIcon,
} from "lucide-react"
import Link from "next/link"
import type React from "react"
import { useCallback, useEffect, useRef, useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { CaseCommentRead, CaseCommentThreadRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseCommentAgentAttribution,
  CaseCommentAgentInvocationList,
} from "@/components/cases/case-comment-agent"
import { CaseCommentEditor } from "@/components/cases/case-comment-editor"
import { useOptionalCaseCommentThread } from "@/components/cases/case-comment-thread-context"
import { CaseCommentViewer } from "@/components/cases/case-description-editor"
import {
  CaseEventTimestamp,
  CaseUserAvatar,
} from "@/components/cases/case-panel-common"
import { MentionHint } from "@/components/mentions/mention-hint"
import { MentionPopover } from "@/components/mentions/mention-popover"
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
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Drawer, DrawerContent } from "@/components/ui/drawer"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { Form, FormField, FormItem, FormMessage } from "@/components/ui/form"
import {
  RowMenu,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useAuth } from "@/hooks/use-auth"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useTiptapMentions } from "@/hooks/use-tiptap-mentions"
import { SYSTEM_USER_READ, User } from "@/lib/auth"
import { executionId, getWorkflowExecutionUrl } from "@/lib/event-history"
import {
  useCaseComments,
  useCaseCommentThreads,
  useCompactWorkflowExecution,
  useCreateCaseComment,
  useDeleteCaseComment,
  useUpdateCaseComment,
} from "@/lib/hooks"
import { cn, INSET_SURFACE } from "@/lib/utils"

/**
 * Validates the display text in the composer. The length limit lives in
 * `commentWireSchema` because it applies to the serialized value the API
 * receives, which can be longer than the display text.
 */
const commentFormSchema = z.object({
  content: z.string().min(1, { message: "Comment cannot be empty" }),
})

/** Validates the wire value sent to the API after mentions are serialized. */
const commentWireSchema = z
  .string()
  .max(25000, { message: "Comment cannot be longer than 25000 characters" })

/** Inline edits have no mentions, so display and wire text are the same. */
const commentEditFormSchema = z.object({
  content: commentFormSchema.shape.content.pipe(commentWireSchema),
})

type CommentFormSchema = z.infer<typeof commentFormSchema>

function getCommentUser(comment: CaseCommentRead) {
  return new User(comment.user ?? SYSTEM_USER_READ)
}

type WorkflowCommentStatus = "running" | "succeeded" | "failed"

function getWorkflowCommentStatus(
  comment: CaseCommentRead
): WorkflowCommentStatus {
  if (!comment.workflow) {
    return "running"
  }
  return comment.workflow.status
}

function getWorkflowStatusBadge(status: WorkflowCommentStatus) {
  switch (status) {
    case "succeeded":
      return (
        <span
          aria-label="Completed"
          className="inline-flex items-center"
          role="img"
        >
          <CircleCheckIcon className="size-4 text-green-600" />
          <span className="sr-only">Completed</span>
        </span>
      )
    case "failed":
      return (
        <span
          aria-label="Error"
          className="inline-flex items-center"
          role="img"
        >
          <XCircleIcon className="size-4 text-red-600" />
          <span className="sr-only">Error</span>
        </span>
      )
    default:
      return (
        <span
          aria-label="In progress"
          className="inline-flex items-center"
          role="img"
        >
          <ClockIcon className="size-3.5 animate-pulse text-amber-500" />
          <span className="sr-only">In progress</span>
        </span>
      )
  }
}

function getWorkflowRunPath(
  workspaceId: string,
  wfExecId: string | null | undefined
): string | null {
  if (!wfExecId) {
    return null
  }
  try {
    const { wf, exec } = executionId(wfExecId)
    return getWorkflowExecutionUrl("", workspaceId, wf, exec)
  } catch {
    return null
  }
}

const MAX_THREAD_PARTICIPANT_AVATARS = 5

type ThreadParticipant =
  | { kind: "user"; key: string; user: User }
  | { kind: "agent"; key: string; presetName: string }
  | { kind: "workflow"; key: string; title: string }

function formatReplyCount(count: number): string {
  return count === 1 ? "1 reply" : `${count} replies`
}

function getThreadReplyParticipants(
  replies: CaseCommentRead[]
): ThreadParticipant[] {
  const seen = new Set<string>()
  const participants: ThreadParticipant[] = []

  for (const reply of replies) {
    if (reply.is_deleted) {
      continue
    }
    if (reply.agent) {
      const key = `agent:${reply.agent.preset_slug}`
      if (!seen.has(key)) {
        seen.add(key)
        participants.push({
          kind: "agent",
          key,
          presetName: reply.agent.preset_name,
        })
      }
      continue
    }
    if (reply.workflow) {
      const key = `workflow:${reply.workflow.workflow_id ?? reply.workflow.title}`
      if (!seen.has(key)) {
        seen.add(key)
        participants.push({
          kind: "workflow",
          key,
          title: reply.workflow.title,
        })
      }
      continue
    }
    const user = getCommentUser(reply)
    const key = `user:${user.id}`
    if (!seen.has(key)) {
      seen.add(key)
      participants.push({ kind: "user", key, user })
    }
  }

  return participants
}

function ThreadParticipantAvatar({
  participant,
}: {
  participant: ThreadParticipant
}) {
  if (participant.kind === "agent") {
    return (
      <Avatar aria-hidden="true" className="size-5 rounded-md">
        <AvatarFallback className="rounded-md bg-muted text-muted-foreground">
          <MousePointerClickIcon className="size-3" />
        </AvatarFallback>
      </Avatar>
    )
  }
  if (participant.kind === "workflow") {
    return (
      <Avatar aria-hidden="true" className="size-5 rounded-md">
        <AvatarFallback className="rounded-md bg-muted text-muted-foreground">
          <WorkflowIcon className="size-3" />
        </AvatarFallback>
      </Avatar>
    )
  }
  const initial = participant.user
    .getDisplayName()
    .substring(0, 1)
    .toUpperCase()
  return (
    <Avatar aria-hidden="true" className="size-5 rounded-md">
      <AvatarFallback className="rounded-md text-[10px] font-medium">
        {initial}
      </AvatarFallback>
    </Avatar>
  )
}

function ThreadRepliesBar({
  replies,
  replyCount,
  isActive,
  onOpen,
}: {
  replies: CaseCommentRead[]
  replyCount: number
  isActive: boolean
  onOpen: () => void
}) {
  const participants = getThreadReplyParticipants(replies)
  const visibleParticipants = participants.slice(
    0,
    MAX_THREAD_PARTICIPANT_AVATARS
  )
  const overflowCount = participants.length - visibleParticipants.length

  return (
    <div className="pt-4">
      <button
        type="button"
        onClick={onOpen}
        aria-expanded={isActive}
        className="group/replies inline-flex items-center gap-2 rounded text-xs focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      >
        {visibleParticipants.length > 0 ? (
          <span className="flex items-center gap-1">
            {visibleParticipants.map((participant) => (
              <ThreadParticipantAvatar
                key={participant.key}
                participant={participant}
              />
            ))}
            {overflowCount > 0 ? (
              <span className="pl-0.5 text-[11px] text-muted-foreground">
                +{overflowCount}
              </span>
            ) : null}
          </span>
        ) : null}
        <span className="font-medium text-primary group-hover/replies:underline">
          {formatReplyCount(replyCount)}
        </span>
        <ChevronRight
          aria-hidden="true"
          className="size-3.5 text-primary opacity-0 transition-opacity group-hover/replies:opacity-100"
        />
      </button>
    </div>
  )
}

/**
 * Case comment list showing top-level comments with Slack-style thread previews
 * and a composer for creating new top-level comments.
 */
export function CommentSection({
  caseId,
  workspaceId,
}: {
  caseId: string
  workspaceId: string
}) {
  const { user: currentUser } = useAuth()
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const repliesEnabled = hasEntitlement("case_addons")
  const threadContext = useOptionalCaseCommentThread()
  const [fallbackThreadId, setFallbackThreadId] = useState<string | null>(null)
  const { caseComments, caseCommentsIsLoading, caseCommentsError } =
    useCaseComments({
      caseId,
      workspaceId,
      enabled: !repliesEnabled,
    })
  const {
    caseCommentThreads,
    caseCommentThreadsIsLoading,
    caseCommentThreadsError,
  } = useCaseCommentThreads({
    caseId,
    workspaceId,
    enabled: repliesEnabled,
  })
  const [editingCommentId, setEditingCommentId] = useState<string | null>(null)

  const activeThreadId = threadContext
    ? threadContext.activeThreadId
    : fallbackThreadId
  const handleOpenThread = useCallback(
    (threadId: string) => {
      if (threadContext) {
        threadContext.openThread(threadId)
        return
      }
      setFallbackThreadId(threadId)
    },
    [threadContext]
  )
  const handleCloseFallbackThread = useCallback(() => {
    setFallbackThreadId(null)
  }, [])

  if (
    entitlementsLoading ||
    caseCommentThreadsIsLoading ||
    caseCommentsIsLoading
  ) {
    return (
      <div className="space-y-4 p-4">
        <CommentThreadSkeleton />
        <CommentThreadSkeleton />
      </div>
    )
  }

  if (caseCommentThreadsError || caseCommentsError) {
    return (
      <div className="flex items-center justify-center p-8">
        <div className="flex items-center gap-2 text-red-600">
          <AlertCircle className="h-4 w-4" />
          <span className="text-sm">Failed to load comments</span>
        </div>
      </div>
    )
  }

  return (
    <div className="mx-auto w-full space-y-4">
      <div className="space-y-3">
        {repliesEnabled
          ? caseCommentThreads?.map((thread) => (
              <CommentThread
                key={thread.comment.id}
                caseId={caseId}
                workspaceId={workspaceId}
                thread={thread}
                currentUserId={currentUser?.id ?? null}
                editingCommentId={editingCommentId}
                isThreadOpen={activeThreadId === thread.comment.id}
                onOpenThread={handleOpenThread}
                onEdit={(commentId) => setEditingCommentId(commentId)}
                onStopEditing={() => setEditingCommentId(null)}
              />
            ))
          : caseComments
              ?.filter((comment) => comment.parent_id === null)
              .map((comment) => (
                <CommentThreadShell key={comment.id}>
                  <CommentRow
                    caseId={caseId}
                    workspaceId={workspaceId}
                    comment={comment}
                    currentUserId={currentUser?.id ?? null}
                    isEditing={editingCommentId === comment.id}
                    onEdit={() => setEditingCommentId(comment.id)}
                    onStopEditing={() => setEditingCommentId(null)}
                  />
                </CommentThreadShell>
              ))}
      </div>
      <CommentComposer caseId={caseId} workspaceId={workspaceId} />

      {!threadContext && repliesEnabled ? (
        <Drawer
          open={fallbackThreadId !== null}
          onOpenChange={(open) => {
            if (!open) {
              handleCloseFallbackThread()
            }
          }}
          swipeDirection="right"
        >
          <DrawerContent className="w-full p-0 sm:max-w-xl">
            {fallbackThreadId ? (
              <CaseCommentThreadPanel
                caseId={caseId}
                workspaceId={workspaceId}
                threadId={fallbackThreadId}
                onClose={handleCloseFallbackThread}
              />
            ) : null}
          </DrawerContent>
        </Drawer>
      ) : null}
    </div>
  )
}

function CommentThreadShell({ children }: { children: React.ReactNode }) {
  return (
    <section
      className={cn(
        "overflow-hidden rounded-lg border border-border/60 px-5 py-4",
        INSET_SURFACE
      )}
    >
      {children}
    </section>
  )
}

function CommentThread({
  caseId,
  workspaceId,
  thread,
  currentUserId,
  editingCommentId,
  isThreadOpen,
  onOpenThread,
  onEdit,
  onStopEditing,
}: {
  caseId: string
  workspaceId: string
  thread: CaseCommentThreadRead
  currentUserId: string | null
  editingCommentId: string | null
  isThreadOpen: boolean
  onOpenThread: (threadId: string) => void
  onEdit: (commentId: string) => void
  onStopEditing: () => void
}) {
  const { comment } = thread
  const replies = thread.replies ?? []
  const replyCount = thread.reply_count ?? replies.length
  const canReply = !comment.is_deleted
  const hasReplies = replyCount > 0

  return (
    <section
      className={cn(
        "overflow-hidden rounded-lg border border-border/60 px-5 py-4 transition-colors",
        INSET_SURFACE,
        isThreadOpen && "border-primary/40"
      )}
    >
      <CommentRow
        caseId={caseId}
        workspaceId={workspaceId}
        comment={comment}
        currentUserId={currentUserId}
        isEditing={editingCommentId === comment.id}
        onEdit={() => onEdit(comment.id)}
        onStopEditing={onStopEditing}
        headerActions={
          canReply ? (
            <TooltipProvider delayDuration={300}>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className={cn(
                      "size-6 rounded-md text-muted-foreground hover:text-foreground",
                      isThreadOpen
                        ? "opacity-100"
                        : "opacity-0 focus-visible:opacity-100 group-hover:opacity-100"
                    )}
                    aria-label="Reply in thread"
                    onClick={() => onOpenThread(comment.id)}
                  >
                    <MessageSquare className="size-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="top">Reply in thread</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          ) : null
        }
      />

      {hasReplies ? (
        <ThreadRepliesBar
          replies={replies}
          replyCount={replyCount}
          isActive={isThreadOpen}
          onOpen={() => onOpenThread(comment.id)}
        />
      ) : null}
    </section>
  )
}

/**
 * Full thread side panel replacing the case chat sidebar when a comment thread
 * is opened. Shows the root comment, all replies, a bottom-pinned reply
 * composer, and a top-right X button to exit.
 */
export function CaseCommentThreadPanel({
  caseId,
  workspaceId,
  threadId,
  onClose,
}: {
  caseId: string
  workspaceId: string
  threadId: string
  onClose: () => void
}) {
  const { user: currentUser } = useAuth()
  const {
    caseCommentThreads,
    caseCommentThreadsIsLoading,
    caseCommentThreadsError,
  } = useCaseCommentThreads({
    caseId,
    workspaceId,
    enabled: true,
  })
  const [editingCommentId, setEditingCommentId] = useState<string | null>(null)
  const scrollContainerRef = useRef<HTMLDivElement>(null)

  const thread = caseCommentThreads?.find(
    (candidate) => candidate.comment.id === threadId
  )
  const replies = thread?.replies ?? []
  const replyCount = thread?.reply_count ?? replies.length
  const canReply = thread ? !thread.comment.is_deleted : false

  useEffect(() => {
    setEditingCommentId(null)
  }, [threadId])

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) {
        return
      }
      if (editingCommentId !== null) {
        return
      }
      onClose()
    }
    window.addEventListener("keydown", handleKeyDown)
    return () => {
      window.removeEventListener("keydown", handleKeyDown)
    }
  }, [editingCommentId, onClose])

  const handleReplySubmitted = useCallback(() => {
    requestAnimationFrame(() => {
      const container = scrollContainerRef.current
      if (container) {
        container.scrollTop = container.scrollHeight
      }
    })
  }, [])

  function renderThreadBody() {
    if (caseCommentThreadsIsLoading) {
      return (
        <div className="p-4">
          <CommentThreadSkeleton />
        </div>
      )
    }
    if (caseCommentThreadsError) {
      return (
        <div className="flex items-center justify-center p-8">
          <div className="flex items-center gap-2 text-red-600">
            <AlertCircle className="size-4" />
            <span className="text-sm">Failed to load thread</span>
          </div>
        </div>
      )
    }
    if (!thread) {
      return (
        <div className="flex items-center justify-center p-8">
          <p className="text-sm text-muted-foreground">
            This thread is no longer available.
          </p>
        </div>
      )
    }
    return (
      <div className="divide-y divide-border/60">
        <div className="px-4 py-5">
          <CommentRow
            caseId={caseId}
            workspaceId={workspaceId}
            comment={thread.comment}
            currentUserId={currentUser?.id ?? null}
            isEditing={editingCommentId === thread.comment.id}
            onEdit={() => setEditingCommentId(thread.comment.id)}
            onStopEditing={() => setEditingCommentId(null)}
          />
        </div>

        {replies.length > 0 ? (
          <div className="space-y-7 px-4 py-6">
            {replies.map((reply) => {
              const isSelfReply =
                !reply.is_deleted &&
                !reply.agent &&
                !reply.workflow &&
                currentUser?.id != null &&
                reply.user?.id === currentUser.id
              return (
                <CommentRow
                  key={reply.id}
                  caseId={caseId}
                  workspaceId={workspaceId}
                  comment={reply}
                  currentUserId={currentUser?.id ?? null}
                  isEditing={editingCommentId === reply.id}
                  onEdit={() => setEditingCommentId(reply.id)}
                  onStopEditing={() => setEditingCommentId(null)}
                  layout={isSelfReply ? "chat-end" : "chat-start"}
                />
              )
            })}
          </div>
        ) : null}
      </div>
    )
  }

  return (
    <div
      aria-label="Comment thread"
      className="flex h-full min-h-0 flex-col bg-background"
    >
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/60 px-4 py-2.5">
        <div className="flex min-w-0 items-baseline gap-2">
          <h2 className="truncate text-sm font-medium text-foreground">
            Thread
          </h2>
          {replyCount > 0 ? (
            <span className="shrink-0 text-xs text-muted-foreground">
              {formatReplyCount(replyCount)}
            </span>
          ) : null}
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7 shrink-0 text-muted-foreground hover:text-foreground"
          aria-label="Close thread"
          onClick={onClose}
        >
          <X className="size-4" />
        </Button>
      </div>

      <div
        ref={scrollContainerRef}
        className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden"
      >
        {renderThreadBody()}
      </div>

      {canReply && thread ? (
        <div className="shrink-0 border-t border-border/60 p-3">
          <CommentComposer
            key={thread.comment.id}
            caseId={caseId}
            workspaceId={workspaceId}
            parentId={thread.comment.id}
            placeholder="Reply to thread..."
            autoFocus
            constrainHeight
            onSubmitted={handleReplySubmitted}
          />
        </div>
      ) : null}
    </div>
  )
}

function CommentRow({
  caseId,
  workspaceId,
  comment,
  currentUserId,
  isEditing,
  onEdit,
  onStopEditing,
  headerActions,
  layout = "default",
}: {
  caseId: string
  workspaceId: string
  comment: CaseCommentRead
  currentUserId: string | null
  isEditing: boolean
  onEdit: () => void
  onStopEditing: () => void
  headerActions?: React.ReactNode
  layout?: "default" | "chat-start" | "chat-end"
}) {
  const user = getCommentUser(comment)
  const isWorkflowComment = !!comment.workflow
  // A failed comment may never have started a run, so polling its execution
  // id would only produce 404s; render the badge from the persisted status.
  const persistedStatus = getWorkflowCommentStatus(comment)
  const { execution } = useCompactWorkflowExecution(
    persistedStatus === "failed"
      ? undefined
      : (comment.workflow?.wf_exec_id ?? undefined)
  )
  const workflowStatus = execution
    ? execution.status === "COMPLETED"
      ? "succeeded"
      : execution.status === "RUNNING"
        ? "running"
        : "failed"
    : persistedStatus
  // An action runs without a workflow, so its run has no page to open.
  const workflowRunPath = comment.workflow?.action_name
    ? null
    : getWorkflowRunPath(
        workspaceId,
        execution?.id ?? comment.workflow?.wf_exec_id ?? null
      )
  const workflowBadge =
    comment.workflow?.alias ?? comment.workflow?.action_name ?? null
  const canDeleteAnyComment = useScopeCheck("case:delete") === true
  const isAuthor = currentUserId === comment.user?.id
  const canEdit = !comment.is_deleted && isAuthor && !isWorkflowComment
  const canDelete = !comment.is_deleted && canDeleteAnyComment
  const canManage = canEdit || canDelete
  // Only a bare `/Workflow` command saves with an empty body; the workflow
  // header stands alone in that case. The API rejects blank content otherwise.
  const hasBody = comment.content.trim() !== ""

  function renderBody() {
    if (isEditing) {
      return (
        <InlineCommentEdit
          comment={comment}
          caseId={caseId}
          workspaceId={workspaceId}
          onStopEditing={onStopEditing}
        />
      )
    }
    if (comment.is_deleted) {
      return (
        <p className="text-sm italic text-muted-foreground">Comment deleted</p>
      )
    }
    if (!hasBody) {
      return null
    }
    return (
      <ScrollArea className="w-full">
        <div className="min-w-0 text-sm leading-6">
          <CaseCommentViewer
            content={comment.content}
            workspaceId={workspaceId}
          />
        </div>
      </ScrollArea>
    )
  }

  const isChatLayout = layout !== "default"
  const isChatEnd = layout === "chat-end"
  const body = renderBody()

  return (
    <RowMenuTarget>
      <div
        data-comment-align={isChatLayout ? layout : undefined}
        className={cn(
          "group",
          isChatLayout
            ? cn(
                "flex flex-col gap-1.5",
                isChatEnd ? "items-end" : "items-start"
              )
            : "space-y-3"
        )}
      >
        <div
          className={cn(
            "flex w-full items-start gap-3",
            isChatEnd && "flex-row-reverse"
          )}
        >
          <div
            className={cn("min-w-0 flex-1", isChatEnd && "flex justify-end")}
          >
            {comment.is_deleted ? null : comment.agent ? (
              <CaseCommentAgentAttribution attribution={comment.agent} />
            ) : isWorkflowComment && comment.workflow ? (
              <div className="flex min-w-0 items-center gap-2">
                {getWorkflowStatusBadge(workflowStatus)}
                <span className="truncate text-sm font-medium text-foreground">
                  {comment.workflow.title}
                </span>
                {workflowBadge ? (
                  <Badge
                    variant="outline"
                    className="h-5 shrink-0 rounded-full px-1.5 text-xs leading-none"
                  >
                    {workflowBadge}
                  </Badge>
                ) : null}
                {workflowRunPath ? (
                  <Button
                    asChild
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-6 rounded-md text-muted-foreground hover:text-foreground"
                  >
                    <Link href={workflowRunPath}>
                      <LinkIcon className="size-3.5" />
                      <span className="sr-only">Open workflow run</span>
                    </Link>
                  </Button>
                ) : null}
              </div>
            ) : (
              <div
                className={cn(
                  "flex min-w-0 items-center gap-2",
                  isChatEnd && "flex-row-reverse"
                )}
              >
                <CaseUserAvatar user={user} size="sm" />
                <span className="truncate text-sm font-medium text-foreground">
                  {user.getDisplayName()}
                </span>
              </div>
            )}
          </div>

          {!isChatLayout ? (
            <div className="flex shrink-0 items-center gap-1 text-sm text-muted-foreground">
              <CaseEventTimestamp
                createdAt={comment.created_at}
                lastEditedAt={comment.last_edited_at}
              />
              {!isEditing && (headerActions || canManage) ? (
                <div className="flex items-center gap-1">
                  {headerActions}
                  {canManage ? (
                    <CommentActionsWithEditing
                      caseId={caseId}
                      workspaceId={workspaceId}
                      comment={comment}
                      allowEdit={canEdit}
                      allowDelete={canDelete}
                      onEdit={onEdit}
                    />
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        {isChatLayout && !isEditing ? (
          <div
            className={cn(
              "max-w-[90%]",
              isChatEnd &&
                "rounded-lg border border-border/60 bg-muted/60 px-3.5 py-2.5"
            )}
          >
            {body}
            <div className="mt-1.5 flex items-center gap-1 text-xs text-muted-foreground">
              <CaseEventTimestamp
                createdAt={comment.created_at}
                lastEditedAt={comment.last_edited_at}
              />
              {headerActions}
              {canManage ? (
                <CommentActionsWithEditing
                  caseId={caseId}
                  workspaceId={workspaceId}
                  comment={comment}
                  allowEdit={canEdit}
                  allowDelete={canDelete}
                  onEdit={onEdit}
                />
              ) : null}
            </div>
          </div>
        ) : body ? (
          <div className={cn(isChatLayout && "w-full")}>{body}</div>
        ) : null}
        {!comment.is_deleted ? (
          <CaseCommentAgentInvocationList mentions={comment.mentions} />
        ) : null}
      </div>
    </RowMenuTarget>
  )
}

function CommentThreadSkeleton() {
  return (
    <div
      className={cn("rounded-lg border border-border/60 p-4", INSET_SURFACE)}
    >
      <div className="space-y-4">
        <div className="flex gap-3">
          <Skeleton className="size-4 rounded-full" />
          <div className="flex-1 space-y-2">
            <div className="flex items-center gap-2">
              <Skeleton className="h-4 w-24" />
              <Skeleton className="h-3 w-16" />
            </div>
            <Skeleton className="h-4 w-3/4" />
          </div>
        </div>
        <div className="border-t border-border/60 pt-4">
          <div className="flex gap-3">
            <Skeleton className="size-4 rounded-full" />
            <div className="flex-1 space-y-2">
              <div className="flex items-center gap-2">
                <Skeleton className="h-4 w-20" />
                <Skeleton className="h-3 w-12" />
              </div>
              <Skeleton className="h-4 w-1/2" />
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

function CommentComposer({
  caseId,
  workspaceId,
  parentId,
  placeholder = "Leave a comment...",
  mode = "default",
  onSubmitted,
  autoFocus = false,
  constrainHeight = false,
}: {
  caseId: string
  workspaceId: string
  parentId?: string
  placeholder?: string
  mode?: "default" | "inline"
  onSubmitted?: () => void
  autoFocus?: boolean
  constrainHeight?: boolean
}) {
  const { createComment, createCommentIsPending } = useCreateCaseComment({
    caseId,
    workspaceId,
  })
  const isInline = mode === "inline"
  const [editor, setEditor] = useState<Editor | null>(null)
  const [isFocused, setIsFocused] = useState(false)
  const [imageUploading, setImageUploading] = useState(false)
  const form = useForm<CommentFormSchema>({
    resolver: zodResolver(commentFormSchema),
    defaultValues: {
      content: "",
    },
    mode: "onSubmit",
  })
  const mentions = useTiptapMentions({
    editor,
    workspaceId,
    // Mentioning people is not gated: the inbox it notifies is on every plan.
    users: { entitlements: [] },
    // A comment may invoke several agents, but runs at most one workflow.
    agents: { entitlements: ["agent_addons", "case_addons"] },
    workflows: { entitlements: ["case_addons"], single: true },
  })

  const content = form.watch("content")
  const trimmedContent = content.trim()
  const serializeMentions = mentions.serialize
  const resetMentions = mentions.reset
  const handleSubmit = useCallback(
    async (values: CommentFormSchema) => {
      const serializedComment = serializeMentions(values.content)
      const nextContent = serializedComment.content.trim()
      const workflowId = serializedComment.workflowId
      // A bare `/Workflow` command still runs and saves with an empty body.
      if (!nextContent && !workflowId) {
        return
      }
      // Validate after removing the transient workflow marker so the limit
      // applies to the exact Markdown sent over the wire.
      const serialized = commentWireSchema.safeParse(nextContent)
      if (!serialized.success) {
        form.setError("content", {
          message: serialized.error.issues[0]?.message,
        })
        return
      }
      try {
        await createComment({
          content: nextContent,
          parent_id: parentId,
          // The `/` menu lists response actions, so the picked id is a response action
          ...(workflowId ? { response_action_id: workflowId } : {}),
        })
        form.reset({ content: "" })
        resetMentions()
        onSubmitted?.()
      } catch (error) {
        console.error("Error creating comment:", error)
      }
    },
    [
      createComment,
      form,
      onSubmitted,
      parentId,
      resetMentions,
      serializeMentions,
    ]
  )

  const handleMentionKeyDownRef = useRef(mentions.handleKeyDown)
  useEffect(() => {
    handleMentionKeyDownRef.current = mentions.handleKeyDown
  }, [mentions.handleKeyDown])

  useEffect(() => {
    if (!editor) {
      return
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (handleMentionKeyDownRef.current(event)) {
        event.stopPropagation()
        return
      }
      if (
        event.key === "Enter" &&
        (event.metaKey || event.ctrlKey) &&
        !event.isComposing
      ) {
        event.preventDefault()
        event.stopPropagation()
        if (createCommentIsPending || imageUploading) {
          return
        }
        void form.handleSubmit(handleSubmit)()
      }
    }
    const editorElement = editor.view.dom
    editorElement.addEventListener("keydown", handleKeyDown, true)
    return () => {
      editorElement.removeEventListener("keydown", handleKeyDown, true)
    }
  }, [createCommentIsPending, editor, form, handleSubmit, imageUploading])

  return (
    <div
      className={cn(
        isInline
          ? "w-full"
          : ["rounded-lg border border-border/60 px-4 py-3", INSET_SURFACE]
      )}
    >
      <Form {...form}>
        <form
          onSubmit={form.handleSubmit(handleSubmit)}
          className="flex flex-col gap-2"
        >
          <FormField
            control={form.control}
            name="content"
            render={({ field }) => (
              <FormItem
                className={cn(constrainHeight && "max-h-48 overflow-y-auto")}
              >
                <MentionPopover
                  open={mentions.isOpen}
                  kind={mentions.kind}
                  caret={mentions.caret}
                  sections={mentions.sections}
                  itemCount={mentions.itemCount}
                  activeIndex={mentions.activeIndex}
                  isLoading={mentions.isLoading}
                  locked={mentions.locked}
                  listsPeople={mentions.users === "enabled"}
                  agentsLocked={mentions.agentsLocked}
                  hasError={mentions.hasError}
                  onSelect={mentions.selectSuggestion}
                >
                  <CaseCommentEditor
                    value={field.value}
                    onChange={field.onChange}
                    caseId={caseId}
                    workspaceId={workspaceId}
                    placeholder={placeholder}
                    mode={mode}
                    autoFocus={autoFocus}
                    onBlur={() => {
                      field.onBlur()
                      setIsFocused(false)
                      mentions.dismiss()
                    }}
                    onFocus={() => setIsFocused(true)}
                    onUploadingChange={setImageUploading}
                    onEditorReady={setEditor}
                  />
                </MentionPopover>
                <FormMessage />
              </FormItem>
            )}
          />

          <div className="flex items-end justify-between gap-2">
            <MentionHint
              show={isFocused && !trimmedContent}
              users={mentions.users}
              agents={mentions.agents}
              workflows={mentions.workflows}
            />
            <div className="ml-auto flex items-center gap-2">
              {imageUploading ? (
                <span className="text-xs text-muted-foreground">
                  Uploading image…
                </span>
              ) : null}
              <Button
                type="submit"
                variant="outline"
                size="icon"
                className="size-7 shrink-0 rounded-full border-border/70"
                disabled={
                  createCommentIsPending || imageUploading || !trimmedContent
                }
                aria-label="Send"
              >
                <ArrowUpIcon className="size-3.5" />
                <span className="sr-only">Send</span>
              </Button>
            </div>
          </div>
        </form>
      </Form>
    </div>
  )
}

function InlineCommentEdit({
  comment,
  caseId,
  workspaceId,
  onStopEditing,
}: {
  comment: CaseCommentRead
  caseId: string
  workspaceId: string
  onStopEditing: () => void
}) {
  const { updateComment, updateCommentIsPending } = useUpdateCaseComment({
    caseId,
    workspaceId,
    commentId: comment.id,
  })
  const [editor, setEditor] = useState<Editor | null>(null)
  const [imageUploading, setImageUploading] = useState(false)
  const form = useForm<CommentFormSchema>({
    resolver: zodResolver(commentEditFormSchema),
    defaultValues: {
      content: comment.content,
    },
  })

  const content = form.watch("content")
  const handleSubmit = useCallback(
    async (values: CommentFormSchema) => {
      try {
        await updateComment({
          content: values.content,
        })
        onStopEditing()
        toast({
          title: "Comment updated",
          description: "Your comment has been updated successfully.",
        })
      } catch (error) {
        console.error("Error updating comment:", error)
      }
    },
    [onStopEditing, updateComment]
  )

  useEffect(() => {
    if (!editor) {
      return
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (
        event.key !== "Enter" ||
        (!event.metaKey && !event.ctrlKey) ||
        event.isComposing
      ) {
        return
      }
      event.preventDefault()
      event.stopPropagation()
      if (updateCommentIsPending || imageUploading) {
        return
      }
      void form.handleSubmit(handleSubmit)()
    }
    const editorElement = editor.view.dom
    editorElement.addEventListener("keydown", handleKeyDown, true)
    return () => {
      editorElement.removeEventListener("keydown", handleKeyDown, true)
    }
  }, [editor, form, handleSubmit, imageUploading, updateCommentIsPending])

  return (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(handleSubmit)} className="space-y-3">
        <FormField
          control={form.control}
          name="content"
          render={({ field }) => (
            <FormItem>
              <CaseCommentEditor
                value={field.value}
                onChange={field.onChange}
                caseId={caseId}
                workspaceId={workspaceId}
                placeholder="Edit comment..."
                autoFocus
                onBlur={field.onBlur}
                onUploadingChange={setImageUploading}
                onEditorReady={setEditor}
              />
              <FormMessage />
            </FormItem>
          )}
        />

        <div className="flex items-center justify-end gap-2">
          {imageUploading ? (
            <span className="mr-auto text-xs text-muted-foreground">
              Uploading image…
            </span>
          ) : null}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={onStopEditing}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            size="sm"
            className="h-7 px-2 text-xs"
            disabled={
              updateCommentIsPending || imageUploading || !content.trim()
            }
          >
            Save
          </Button>
        </div>
      </form>
    </Form>
  )
}

function CommentActionsWithEditing({
  caseId,
  workspaceId,
  comment,
  allowEdit,
  allowDelete,
  onEdit,
}: {
  caseId: string
  workspaceId: string
  comment: CaseCommentRead
  allowEdit: boolean
  allowDelete: boolean
  onEdit: () => void
}) {
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false)
  const { deleteComment } = useDeleteCaseComment({
    caseId,
    workspaceId,
    commentId: comment.id,
  })

  const handleDelete = async () => {
    try {
      await deleteComment()
      toast({
        title: "Comment deleted",
        description: "The comment has been deleted.",
      })
    } catch (error) {
      console.error("Error deleting comment:", error)
    }
  }

  return (
    <>
      <RowMenu>
        <DropdownMenuTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            className="size-6 rounded-md text-muted-foreground hover:text-foreground"
          >
            <MoreHorizontal className="size-4" />
            <span className="sr-only">More options</span>
          </Button>
        </DropdownMenuTrigger>
        <RowMenuContent align="end">
          {allowEdit ? (
            <RowMenuItem
              className="flex cursor-pointer items-center gap-2 text-xs"
              onClick={onEdit}
            >
              <PencilIcon className="size-3" />
              Edit
            </RowMenuItem>
          ) : null}
          {allowDelete ? (
            <RowMenuItem
              className="flex cursor-pointer items-center gap-2 text-xs text-destructive focus:text-destructive"
              onClick={() => setShowDeleteConfirm(true)}
            >
              <Trash2Icon className="size-3" />
              Delete
            </RowMenuItem>
          ) : null}
        </RowMenuContent>
      </RowMenu>

      <AlertDialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete this comment?</AlertDialogTitle>
            <AlertDialogDescription>
              You cannot undo this action.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                handleDelete()
                setShowDeleteConfirm(false)
              }}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
