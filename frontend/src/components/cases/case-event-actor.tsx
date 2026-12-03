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
 * An agent, workflow, API key or MCP client that made a case change, or an
 * older change whose maker was never recorded.
 */
export type AutomationActor = {
  id: string
  name: string
  actor: ChangeSetRead
}

/** Who a feed row names as making the change: a person or an automation. */
export type FeedActor = User | AutomationActor

const FALLBACK_NAMES: Partial<Record<ChangeSetRead["actor_type"], string>> = {
  agent: "Agent",
  workflow: "Workflow",
  service_account: "API key",
  external_agent: "MCP client",
  unknown: "Unknown",
}

/**
 * The actor a feed row leads with. Agents, workflows, API keys and MCP clients
 * are named themselves, as are older events with no recorded maker; people by
 * their user, and Tracecat's own changes as Tracecat.
 */
export function getFeedActor(
  event: CaseEventRead,
  users: Record<string, User>
): FeedActor {
  const actor = event.actor
  const fallback = FALLBACK_NAMES[actor.actor_type]
  if (fallback) {
    return {
      id: actor.actor_id ?? actor.actor_type,
      name: actor.actor_name ?? fallback,
      actor,
    }
  }
  return getOnBehalfOf(event, users) ?? SYSTEM_USER
}

/** The person an automation acted for, if any. */
export function getOnBehalfOf(
  event: CaseEventRead,
  users: Record<string, User>
): User | null {
  const personId = event.actor.on_behalf_of_user_id
  return (personId && users[personId]) || null
}

const ICONS: Partial<Record<ChangeSetRead["actor_type"], LucideIcon>> = {
  agent: MousePointerClickIcon,
  external_agent: MousePointerClickIcon,
  workflow: WorkflowIcon,
  service_account: BotIcon,
  unknown: CircleHelpIcon,
}

/**
 * The name of an automation actor with its icon. Agents open their session and
 * workflows their run, for viewers allowed to see them.
 */
export function AutomationActorName({ actor }: { actor: AutomationActor }) {
  const Icon = ICONS[actor.actor.actor_type] ?? BotIcon
  const label = (
    <span className="inline-block font-medium">
      <Icon className="mr-1 inline size-3 align-[-0.125em]" />
      {actor.name}
    </span>
  )
  switch (actor.actor.actor_type) {
    case "agent":
      return (
        <AgentLink sessionId={actor.actor.agent_session_id}>{label}</AgentLink>
      )
    case "workflow":
      return (
        <WorkflowLink wfExecId={actor.actor.wf_exec_id}>{label}</WorkflowLink>
      )
    default:
      return label
  }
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
