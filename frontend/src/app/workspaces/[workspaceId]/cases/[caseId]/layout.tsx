"use client"

import { useParams } from "next/navigation"
import type React from "react"
import { CaseChat } from "@/components/cases/case-chat"
import {
  CaseCommentThreadProvider,
  useOptionalCaseCommentThread,
} from "@/components/cases/case-comment-thread-context"
import { CaseCommentThreadPanel } from "@/components/cases/case-comments-section"
import { ControlsHeader } from "@/components/nav/controls-header"
import { ResizableSidebar } from "@/components/ui/resizable-sidebar"
import { SidebarInset } from "@/components/ui/sidebar"
import { useAutoCollapseSidebar } from "@/hooks/use-auto-collapse-sidebar"
import { useWorkspaceChatOpen } from "@/hooks/use-workspace-chat-open"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Collapses the left nav on narrow viewports. A component rather than a
 * direct hook call because it needs the sidebar context, which only exists
 * inside `SidebarProvider`.
 */
function AutoCollapseSidebar() {
  useAutoCollapseSidebar()
  return null
}

function CaseDetailLayoutShell({
  caseId,
  workspaceId,
  children,
}: {
  caseId: string
  workspaceId: string
  children: React.ReactNode
}) {
  const [chatOpen, setChatOpen] = useWorkspaceChatOpen()
  const threadContext = useOptionalCaseCommentThread()
  const activeThreadId = threadContext?.activeThreadId ?? null
  const isThreadOpen = activeThreadId !== null

  const THREAD_SIDEBAR_INITIAL_WIDTH = 520
  const THREAD_SIDEBAR_MIN_WIDTH = 420
  const THREAD_SIDEBAR_MAX_WIDTH = 760

  let rightSidebar: React.ReactNode = null
  if (isThreadOpen && threadContext) {
    rightSidebar = (
      <ResizableSidebar
        key="comment-thread"
        initial={THREAD_SIDEBAR_INITIAL_WIDTH}
        min={THREAD_SIDEBAR_MIN_WIDTH}
        max={THREAD_SIDEBAR_MAX_WIDTH}
      >
        <CaseCommentThreadPanel
          caseId={caseId}
          workspaceId={workspaceId}
          threadId={activeThreadId}
          onClose={threadContext.closeThread}
        />
      </ResizableSidebar>
    )
  } else if (chatOpen) {
    rightSidebar = (
      <ResizableSidebar key="case-chat">
        <CaseChat caseId={caseId} />
      </ResizableSidebar>
    )
  }

  return (
    <>
      <AutoCollapseSidebar />
      {/* Case content inset */}
      <SidebarInset className="flex-1 min-w-0 mr-px">
        <div className="flex h-full flex-col">
          <ControlsHeader
            onToggleChat={
              isThreadOpen ? undefined : () => setChatOpen((prev) => !prev)
            }
          />
          <div className="flex-1 overflow-y-auto">{children}</div>
        </div>
      </SidebarInset>

      {/* Comment thread sidebar (replaces agent chat while open) */}
      {rightSidebar}
    </>
  )
}

export default function CaseDetailLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const params = useParams<{ caseId: string }>()
  const caseId = params?.caseId
  const workspaceId = useWorkspaceId()

  if (!caseId) {
    return <>{children}</>
  }

  return (
    <CaseCommentThreadProvider caseId={caseId}>
      <CaseDetailLayoutShell caseId={caseId} workspaceId={workspaceId}>
        {children}
      </CaseDetailLayoutShell>
    </CaseCommentThreadProvider>
  )
}
