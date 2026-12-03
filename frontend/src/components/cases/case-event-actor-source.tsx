"use client"

import { BotIcon, type LucideIcon, MousePointerClickIcon } from "lucide-react"
import Link from "next/link"
import type { CaseEventRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { useCaseChatSession } from "@/hooks/use-case-chat-session"
import { SYSTEM_USER, type User } from "@/lib/auth"
import { getWorkflowExecutionUrl, tryExecutionId } from "@/lib/event-history"
import { useAppInfo } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * The person to name for a case event: who it ran on behalf of, or Tracecat
 * when no person stood behind it (for example a scheduled or trigger-started run).
 */
export function getCaseEventPerson(
  event: CaseEventRead,
  users: Record<string, User>
): User {
  const personId = event.actor.on_behalf_of_user_id
  return (personId && users[personId]) || SYSTEM_USER
}

/**
 * Shows how a case event was made when no person made it directly:
 * "via agent", "via workflow", "via MCP client" or "via API key".
 */
export function CaseEventActorSource({ event }: { event: CaseEventRead }) {
  const actor = event.actor
  switch (actor.actor_type) {
    case "agent":
      return <AgentSource sessionId={actor.agent_session_id} />
    case "workflow":
      return <WorkflowSource wfExecId={actor.wf_exec_id} />
    case "external_agent":
      return <SourceLabel icon={MousePointerClickIcon} label="via MCP client" />
    case "service_account":
      return <SourceLabel icon={BotIcon} label="via API key" />
    default:
      // Older events and Tracecat's own changes inside a run may still name it.
      return event.wf_exec_id ? (
        <WorkflowSource wfExecId={event.wf_exec_id} />
      ) : null
  }
}

function SourceLabel({
  icon: Icon,
  label,
}: {
  icon: LucideIcon
  label: string
}) {
  return (
    <span className="inline-flex items-center gap-1">
      <Icon className="size-3" />
      {label}
    </span>
  )
}

function AgentSource({ sessionId }: { sessionId: string | null | undefined }) {
  const canViewSessions = useScopeCheck("agent:read")
  const { openChatSession } = useCaseChatSession()
  if (!sessionId || !canViewSessions) {
    return <SourceLabel icon={MousePointerClickIcon} label="via agent" />
  }
  return (
    <button
      type="button"
      title="Open agent session"
      className="inline-flex items-center gap-1 hover:text-foreground hover:underline"
      onClick={() => openChatSession(sessionId)}
    >
      <MousePointerClickIcon className="size-3" />
      via agent
    </button>
  )
}

function WorkflowSource({ wfExecId }: { wfExecId: string | null | undefined }) {
  const canViewRuns = useScopeCheck("workflow:read")
  const workspaceId = useWorkspaceId()
  const baseUrl = useAppInfo().appInfo?.public_app_url
  const parts = wfExecId ? tryExecutionId(wfExecId) : null
  if (!canViewRuns || !baseUrl || !parts) {
    return <span>via workflow</span>
  }
  return (
    <Link
      href={getWorkflowExecutionUrl(baseUrl, workspaceId, parts.wf, parts.exec)}
      title="Open workflow execution"
      className="hover:text-foreground hover:underline"
      target="_blank"
    >
      via workflow
    </Link>
  )
}
