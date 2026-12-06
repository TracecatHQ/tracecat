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
 * An agent or service account that made a case change, or a change whose
 * maker is unknown.
 */
export type AutomationActor = {
  id: string
  name: string
  icon: LucideIcon
  actor: ChangeSetRead
}

/** Who a feed row names as making the change: a person or an automation. */
export type FeedActor = User | AutomationActor

/**
 * The actor a feed row leads with: always a person, an agent, a service
 * account or Tracecat. Workflows and MCP clients are how the actor acted.
 */
export function getFeedActor(
  event: CaseEventRead,
  users: Record<string, User>
): FeedActor {
  const actor = event.actor
  function named(fallback: string, icon: LucideIcon): AutomationActor {
    return {
      id: actor.actor_id ?? actor.actor_type,
      name: actor.actor_name ?? fallback,
      icon,
      actor,
    }
  }
  switch (actor.actor_type) {
    case "agent":
      return named(
        actor.via === "mcp" ? "MCP client" : "Agent",
        MousePointerClickIcon
      )
    case "service_account":
      return named("Service account", BotIcon)
    case "user": {
      // A person whose user is gone is unknown, never Tracecat.
      const user = actor.actor_id ? users[actor.actor_id] : undefined
      return user ?? named("Unknown", CircleHelpIcon)
    }
    case "unknown":
      return named("Unknown", CircleHelpIcon)
    default:
      return SYSTEM_USER
  }
}

/** The person an agent acted for, if any. */
export function getOnBehalfOf(
  event: CaseEventRead,
  users: Record<string, User>
): User | null {
  const personId = event.actor.on_behalf_of_user_id
  return (personId && users[personId]) || null
}

/**
 * The name of an agent or service account with its icon. Agents open their
 * session, for viewers allowed to see it.
 */
export function AutomationActorName({ actor }: { actor: AutomationActor }) {
  const label = (
    <span className="inline-block font-medium">
      <actor.icon className="mr-1 inline size-3 align-[-0.125em]" />
      {actor.name}
    </span>
  )
  if (actor.actor.actor_type === "agent") {
    return <AgentLink sessionId={actor.actor.actor_id}>{label}</AgentLink>
  }
  return label
}

/**
 * The workflow a change was made via, linking to its run for viewers allowed
 * to see it. Older events have no change set, only the run ID they recorded.
 * Renders nothing for changes made directly.
 */
export function ActorVia({ event }: { event: CaseEventRead }) {
  const { actor } = event
  const olderWorkflowEvent =
    !actor.via && actor.actor_type !== "agent" && !!event.wf_exec_id
  if (actor.via !== "workflow" && !olderWorkflowEvent) {
    return null
  }
  return (
    <span>
      via{" "}
      <WorkflowLink wfExecId={actor.wf_exec_id ?? event.wf_exec_id}>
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
