"use client"

import { useEffect, useState } from "react"
import { agentSessionsListSessions } from "@/client"
import { useAuth } from "@/hooks/use-auth"
import type { SessionListItem } from "@/lib/agents"
import { useWorkspaceId } from "@/providers/workspace-id"
import { SessionDetail } from "./session-detail"

interface SessionChatProps {
  session: SessionListItem
}

export function SessionChat({ session }: SessionChatProps) {
  const workspaceId = useWorkspaceId()
  const { user } = useAuth()

  // Track the forked session ID and pending message
  const [forkedState, setForkedState] = useState<{
    parentSessionId: string
    sessionId: string
    pendingMessage?: string
  } | null>(null)

  // Fetch existing forked session when session changes
  useEffect(() => {
    if (!session?.id || !workspaceId) return

    // Track whether this effect is still current to prevent stale responses
    // from overwriting state when the user switches sessions quickly
    let isCurrent = true

    const fetchForkedSession = async () => {
      try {
        const forkedSessions = await agentSessionsListSessions({
          workspaceId,
          // Keep requests compatible with older API instances during upgrades.
          parentSessionId: session.id,
          createdBy: user?.id,
          limit: 1,
        })
        // Only update state if this effect hasn't been superseded
        if (!isCurrent) return

        if (forkedSessions.length > 0) {
          setForkedState({
            parentSessionId: session.id,
            sessionId: forkedSessions[0].id,
          })
        } else {
          setForkedState(null)
        }
      } catch (err) {
        // Only update state if this effect hasn't been superseded
        if (!isCurrent) return

        console.error("Failed to fetch forked session:", err)
        setForkedState(null)
      }
    }

    fetchForkedSession()

    return () => {
      isCurrent = false
    }
  }, [session?.id, user?.id, workspaceId])

  const activeForkedState =
    forkedState?.parentSessionId === session.id ? forkedState : null
  const activeSessionId = activeForkedState?.sessionId ?? session.id

  const handleForked = (forkedId: string, pendingMessage: string) => {
    setForkedState({
      parentSessionId: session.id,
      sessionId: forkedId,
      pendingMessage,
    })
  }

  const handlePendingMessageSent = () => {
    setForkedState((prev) =>
      prev ? { ...prev, pendingMessage: undefined } : null
    )
  }

  return (
    <SessionDetail
      key={activeSessionId}
      sessionId={activeSessionId}
      parentSessionId={session.id}
      session={session}
      onForked={handleForked}
      pendingMessage={activeForkedState?.pendingMessage}
      onPendingMessageSent={handlePendingMessageSent}
    />
  )
}
