"use client"

import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback } from "react"

import { useOptionalCaseCommentThread } from "@/components/cases/case-comment-thread-context"
import { useWorkspaceChatOpen } from "@/hooks/use-workspace-chat-open"

/** Read and select the case-chat session represented by the current URL. */
export function useCaseChatSession() {
  const pathname = usePathname()
  const router = useRouter()
  const searchParams = useSearchParams()
  const [, setChatOpen] = useWorkspaceChatOpen()
  const threadContext = useOptionalCaseCommentThread()
  const closeThread = threadContext?.closeThread
  const chatId = searchParams?.get("chatId") ?? undefined

  const openChatSession = useCallback(
    (sessionId: string) => {
      const nextParams = new URLSearchParams(searchParams?.toString() ?? "")
      nextParams.set("chatId", sessionId)
      router.replace(`${pathname}?${nextParams.toString()}`, { scroll: false })
      closeThread?.()
      setChatOpen(true)
    },
    [closeThread, pathname, router, searchParams, setChatOpen]
  )

  return { chatId, openChatSession }
}
