"use client"

import type React from "react"
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react"

/** Context value controlling the active case comment thread side panel. */
export interface CaseCommentThreadContextValue {
  /** Root comment ID currently open in the thread side panel, or `null`. */
  activeThreadId: string | null
  /** Open the given root comment thread in the side panel. */
  openThread: (threadId: string) => void
  /** Close the thread side panel. */
  closeThread: () => void
}

const CaseCommentThreadContext =
  createContext<CaseCommentThreadContextValue | null>(null)

/**
 * Provides active comment-thread state for a case detail view so clicking a
 * thread in `CommentSection` opens the thread panel in the right sidebar.
 */
export function CaseCommentThreadProvider({
  caseId,
  children,
}: {
  caseId: string
  children: React.ReactNode
}) {
  const [activeThreadId, setActiveThreadId] = useState<string | null>(null)

  useEffect(() => {
    setActiveThreadId(null)
  }, [caseId])

  const openThread = useCallback((threadId: string) => {
    setActiveThreadId(threadId)
  }, [])

  const closeThread = useCallback(() => {
    setActiveThreadId(null)
  }, [])

  const value = useMemo<CaseCommentThreadContextValue>(
    () => ({
      activeThreadId,
      openThread,
      closeThread,
    }),
    [activeThreadId, openThread, closeThread]
  )

  return (
    <CaseCommentThreadContext.Provider value={value}>
      {children}
    </CaseCommentThreadContext.Provider>
  )
}

/**
 * Read the nearest case comment thread context, or `null` when rendered
 * outside `CaseDetailLayout` (for example in an embedded drawer or artifact).
 */
export function useOptionalCaseCommentThread(): CaseCommentThreadContextValue | null {
  return useContext(CaseCommentThreadContext)
}
