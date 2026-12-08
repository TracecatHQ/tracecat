"use client"

import {
  BotIcon,
  CircleHelpIcon,
  type LucideIcon,
  MousePointerClickIcon,
  UndoIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import type { ChangeSetRead, UserRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { UserHoverCard } from "@/components/user-hover-card"
import { useCaseChatSession } from "@/hooks/use-case-chat-session"
import { SYSTEM_USER, User } from "@/lib/auth"
import { getWorkflowExecutionUrl, tryExecutionId } from "@/lib/event-history"
import { useAppInfo } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * An agent or service account that made a change, or a change whose maker
 * is unknown.
 */
type AutomationActor = {
  id: string
  name: string
  icon: LucideIcon
  actor: ChangeSetRead
}

/** Who a history entry names as making the change: a person or an automation. */
export type FeedActor = User | AutomationActor

/**
 * The actor a history entry leads with: always a person, an agent, a service
 * account or Tracecat. Workflows and MCP clients are how the actor acted.
 */
export function getFeedActor(
  actor: ChangeSetRead,
  users: Record<string, User>
): FeedActor {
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
  actor: ChangeSetRead,
  users: Record<string, User>
): User | null {
  const personId = actor.on_behalf_of_user_id
  return (personId && users[personId]) || null
}

/**
 * A person's name with their hover card, or an automation's name and icon.
 * A person no longer in the workspace, such as a deleted user an event still
 * names as assignee, reads "Deleted user".
 */
export function EventActor({ user }: { user: FeedActor | undefined }) {
  if (user === undefined) {
    return <span className="font-medium">Deleted user</span>
  }
  if (!(user instanceof User)) {
    return <AutomationActorName actor={user} />
  }
  return (
    <UserHoverCard user={user}>
      <span
        // Focusable, so the hover card also opens from the keyboard.
        tabIndex={0}
        className="inline-block cursor-pointer font-medium hover:underline"
      >
        {user.getDisplayName()}
      </span>
    </UserHoverCard>
  )
}

/**
 * Who made a change, whom an agent acted for, and the workflow it came
 * through, as table histories show it. ``users`` are the people the history
 * response names.
 */
export function ChangeActor({
  actor,
  users,
}: {
  actor: ChangeSetRead | null | undefined
  users: Record<string, User>
}) {
  if (!actor) {
    return <span className="font-medium">Unknown</span>
  }
  const onBehalfOf = getOnBehalfOf(actor, users)
  return (
    <>
      <EventActor user={getFeedActor(actor, users)} />
      {onBehalfOf && (
        <span className="text-muted-foreground">
          for <EventActor user={onBehalfOf} />
        </span>
      )}
      {actor.via === "workflow" && (
        <span className="text-muted-foreground">
          <ActorVia actor={actor} />
        </span>
      )}
    </>
  )
}

/**
 * Marks a change an agent or a workflow made that a person later replaced
 * directly: "Overridden by <person>".
 */
export function OverriddenByBadge({
  overriddenBy,
  users,
}: {
  overriddenBy: ChangeSetRead
  users: Record<string, User>
}) {
  return (
    <span className="inline-flex items-center gap-1 rounded-md border px-1.5 py-px text-[11px] text-muted-foreground">
      <UndoIcon className="size-3" />
      Overridden by <EventActor user={getFeedActor(overriddenBy, users)} />
    </span>
  )
}

/**
 * An agent's or a workflow's change a person later overrode, or the person's
 * change that overrode it.
 */
export function isOverrideEvent(event: {
  overridden_by?: ChangeSetRead | null
  is_override?: boolean
}): boolean {
  return Boolean(event.overridden_by) || Boolean(event.is_override)
}

/**
 * The name of an agent or service account with its icon. Agents open their
 * session, for viewers allowed to see it.
 */
function AutomationActorName({ actor }: { actor: AutomationActor }) {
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

/** Index the users a history response names by ID. */
export function usersById(users: readonly UserRead[]): Record<string, User> {
  const result: Record<string, User> = {}
  for (const user of users) {
    result[user.id] = new User(user)
  }
  return result
}

function AgentLink({
  sessionId,
  children,
}: {
  sessionId: string | null | undefined
  children: React.ReactNode
}) {
  const canViewSessions = useScopeCheck("agent:read")
  // The chat page also needs agent:execute; read-only viewers stay on the page.
  const canOpenChatPage = useScopeCheck("agent:execute")
  const { openChatSession } = useCaseChatSession()
  const workspaceId = useWorkspaceId()
  const pathname = usePathname()
  if (!sessionId || !canViewSessions) {
    return children
  }
  // Case pages (the case list's drawer and a case's own page) open the session
  // in the case chat sidebar. Elsewhere, such as table history, link to the
  // session's chat page.
  const onCaseSurface = /\/cases(\/|$)/.test(pathname ?? "")
  if (!onCaseSurface) {
    if (!canOpenChatPage) {
      return children
    }
    return (
      <Link
        href={`/workspaces/${workspaceId}/chat/${sessionId}`}
        title="Open agent session"
        className="hover:underline"
      >
        {children}
      </Link>
    )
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

/** Link children to a workflow run for viewers allowed to see it; else render them plain. */
export function WorkflowLink({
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
