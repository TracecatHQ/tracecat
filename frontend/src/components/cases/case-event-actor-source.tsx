"use client"

import {
  BotIcon,
  ExternalLinkIcon,
  type LucideIcon,
  MousePointerClickIcon,
} from "lucide-react"
import Link from "next/link"
import type { CaseEventRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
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
  if (!personId) {
    return SYSTEM_USER
  }
  return users[personId] ?? SYSTEM_USER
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
      return <WorkflowExecutionLink wfExecId={actor.wf_exec_id} />
    case "external_agent":
      return (
        <SourceLabel
          icon={MousePointerClickIcon}
          label="via MCP client"
          tooltip="Made through Tracecat's MCP server by an external AI client"
        />
      )
    case "service_account":
      return <SourceLabel icon={BotIcon} label="via API key" />
    default:
      // Older events and Tracecat's own changes inside a run may still name it.
      if (event.wf_exec_id) {
        return <WorkflowExecutionLink wfExecId={event.wf_exec_id} />
      }
      return null
  }
}

function SourceLabel({
  icon: Icon,
  label,
  tooltip,
}: {
  icon: LucideIcon
  label: string
  tooltip?: string
}) {
  const content = (
    <span className="inline-flex items-center gap-1">
      <Icon className="size-3" />
      {label}
    </span>
  )
  if (!tooltip) {
    return content
  }
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>{content}</TooltipTrigger>
        <TooltipContent>{tooltip}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

function AgentSource({ sessionId }: { sessionId: string | null | undefined }) {
  const canViewSessions = useScopeCheck("agent:read")
  const { openChatSession } = useCaseChatSession()
  if (!sessionId || !canViewSessions) {
    return <SourceLabel icon={MousePointerClickIcon} label="via agent" />
  }
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            className="inline-flex items-center gap-1 hover:text-foreground hover:underline"
            onClick={() => openChatSession(sessionId)}
          >
            <MousePointerClickIcon className="size-3" />
            via agent
          </button>
        </TooltipTrigger>
        <TooltipContent>Open agent session</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

/**
 * Links "via workflow" to the run for viewers with `workflow:read`, when
 * `wfExecId` is a full execution ID; otherwise shows a plain label.
 */
function WorkflowExecutionLink({
  wfExecId,
}: {
  wfExecId: string | null | undefined
}) {
  const canViewRuns = useScopeCheck("workflow:read")
  const workspaceId = useWorkspaceId()
  const { appInfo } = useAppInfo()
  const baseUrl = appInfo?.public_app_url
  const parts = wfExecId ? tryExecutionId(wfExecId) : null
  const url =
    canViewRuns && baseUrl && parts
      ? getWorkflowExecutionUrl(baseUrl, workspaceId, parts.wf, parts.exec)
      : null
  if (!url) {
    return <span>via workflow</span>
  }
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <Link
            href={url}
            className="hover:text-foreground hover:underline"
            target="_blank"
          >
            via workflow
          </Link>
        </TooltipTrigger>
        <TooltipContent className="flex items-center gap-2">
          Open workflow execution <ExternalLinkIcon className="size-3" />
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}
