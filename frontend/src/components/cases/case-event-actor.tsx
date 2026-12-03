"use client"

import {
  BotIcon,
  CircleHelpIcon,
  type LucideIcon,
  MousePointerClickIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import type { CaseEventRead, ChangeSetRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { useCaseChatSession } from "@/hooks/use-case-chat-session"
import { SYSTEM_USER, type User } from "@/lib/auth"
import { getWorkflowExecutionUrl, tryExecutionId } from "@/lib/event-history"
import { useAppInfo } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * An agent or service account that made a case change, or an older change
 * whose maker was never recorded.
 */
export type AutomationActor = {
  id: string
  name: string
  actor: ChangeSetRead
}

/** Who a feed row names as making the change: a person or an automation. */
export type FeedActor = User | AutomationActor

const UNKNOWN_ACTOR_NAME = "Unknown"

function fallbackName(actor: ChangeSetRead): string | null {
  switch (actor.actor_type) {
    case "agent":
      return actor.via === "mcp" ? "MCP client" : "Agent"
    case "service_account":
      return "Service account"
    case "unknown":
      return UNKNOWN_ACTOR_NAME
    default:
      return null
  }
}

/**
 * The actor a feed row leads with: always a person, an agent, a service
 * account or Tracecat. Workflows and MCP clients are how the actor acted.
 */
export function getFeedActor(
  event: CaseEventRead,
  users: Record<string, User>
): FeedActor {
  const actor = event.actor
  const fallback = fallbackName(actor)
  if (fallback) {
    return {
      id: actor.actor_id ?? actor.actor_type,
      name: actor.actor_name ?? fallback,
      actor,
    }
  }
  if (actor.actor_type === "user" && actor.actor_id) {
    return users[actor.actor_id] ?? SYSTEM_USER
  }
  return SYSTEM_USER
}

/** The person an agent acted for, if any. */
export function getOnBehalfOf(
  event: CaseEventRead,
  users: Record<string, User>
): User | null {
  const personId = event.actor.on_behalf_of_user_id
  return (personId && users[personId]) || null
}

const ICONS: Partial<Record<ChangeSetRead["actor_type"], LucideIcon>> = {
  agent: MousePointerClickIcon,
  service_account: BotIcon,
  unknown: CircleHelpIcon,
}

/**
 * The name of an agent or service account with its icon. Agents open their
 * session, for viewers allowed to see it.
 */
export function AutomationActorName({ actor }: { actor: AutomationActor }) {
  const Icon = ICONS[actor.actor.actor_type] ?? BotIcon
  const label = (
    <span className="inline-block font-medium">
      <Icon className="mr-1 inline size-3 align-[-0.125em]" />
      {actor.name}
    </span>
  )
  if (actor.actor.actor_type === "agent") {
    return (
      <AgentLink sessionId={actor.actor.agent_session_id}>{label}</AgentLink>
    )
  }
  return label
}

/**
 * The workflow a change was made via, linking to its run for viewers allowed
 * to see it. Renders nothing for changes made directly.
 */
export function ActorVia({ actor }: { actor: ChangeSetRead }) {
  if (actor.via !== "workflow") {
    return null
  }
  return (
    <span>
      via{" "}
      <WorkflowLink wfExecId={actor.wf_exec_id}>
        <span className="inline-block font-medium">
          <WorkflowIcon className="mr-1 inline size-3 align-[-0.125em]" />
          {actor.wf_title ?? "a workflow"}
        </span>
      </WorkflowLink>
    </span>
  )
}

function AgentLink({
  sessionId,
  children,
}: {
  sessionId: string | null | undefined
  children: React.ReactNode
}) {
  const canViewSessions = useScopeCheck("agent:read")
  const { openChatSession } = useCaseChatSession()
  if (!sessionId || !canViewSessions) {
    return children
  }
  return (
    <button
      type="button"
      title="Open agent session"
      className="hover:underline"
      onClick={() => openChatSession(sessionId)}
    >
      {children}
    </button>
  )
}

function WorkflowLink({
  wfExecId,
  children,
}: {
  wfExecId: string | null | undefined
  children: React.ReactNode
}) {
  const canViewRuns = useScopeCheck("workflow:read")
  const workspaceId = useWorkspaceId()
  const baseUrl = useAppInfo().appInfo?.public_app_url
  const parts = wfExecId ? tryExecutionId(wfExecId) : null
  if (!canViewRuns || !baseUrl || !parts) {
    return children
  }
  return (
    <Link
      href={getWorkflowExecutionUrl(baseUrl, workspaceId, parts.wf, parts.exec)}
      title="Open workflow execution"
      className="hover:underline"
      target="_blank"
    >
      {children}
    </Link>
  )
}
