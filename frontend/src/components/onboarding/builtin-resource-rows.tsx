"use client"

import {
  AlertTriangleIcon,
  ClockIcon,
  DiamondIcon,
  LockIcon,
  MoreHorizontalIcon,
  MousePointerClickIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import type {
  AgentStatusRead,
  ConnectionRead,
  ContentPackRead,
  ResourceCollisionRead,
  SkillStatusRead,
  SyncResourceType,
  WorkflowStatusRead,
} from "@/client"
import { getIcon, getIconSource } from "@/components/icons"
import {
  agentMissingConnections,
  connectionById,
  connectionByName,
  formatScheduleCadence,
  vendorInitials,
} from "@/components/onboarding/setup-tracecat-model"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { getApiErrorDetail } from "@/lib/errors"
import { cn } from "@/lib/utils"

/** Target descriptor passed to {@link DetachDialog} from a built-in resource row. */
export interface DetachTarget {
  resourceType: SyncResourceType
  localId: string
  currentName: string
}

function hasVendorIcon(namespace: string | undefined): boolean {
  if (!namespace) return false
  const source = getIconSource(namespace)
  return source !== "default" && source !== getIconSource("tools")
}

function avatarSizeClass(size: "sm" | "md" | "lg"): string {
  if (size === "sm") return "size-4 text-[8px]"
  if (size === "lg") return "size-7 text-[11px]"
  return "size-5 text-[9px]"
}

function logoPaddingClass(size: "sm" | "md" | "lg"): string {
  if (size === "lg") return "p-1"
  return "p-0.5"
}

/** Render a vendor logo (or initials fallback) for a content-pack connection. */
export function VendorAvatar({
  connection,
  size = "md",
  muted = false,
}: {
  connection: ConnectionRead
  size?: "sm" | "md" | "lg"
  muted?: boolean
}) {
  if (hasVendorIcon(connection.namespace)) {
    return getIcon(connection.namespace, {
      inline: true,
      "aria-hidden": true,
      className: cn(
        "shrink-0 rounded",
        avatarSizeClass(size),
        logoPaddingClass(size),
        muted && "opacity-50"
      ),
    })
  }
  return (
    <span
      className={cn(
        "flex shrink-0 items-center justify-center rounded border bg-muted font-semibold text-muted-foreground",
        avatarSizeClass(size),
        muted && "opacity-50"
      )}
      aria-hidden="true"
    >
      {vendorInitials(connection)}
    </span>
  )
}

/** Render the badge marking a resource as shipped with the built-in content pack. */
export function BuiltInPill() {
  return (
    <span className="inline-flex items-center gap-1 rounded border bg-muted/20 px-1.5 text-[11px] leading-[18px] text-muted-foreground">
      <LockIcon className="size-2.5" />
      Built-in
    </span>
  )
}

function StatePill({ on, label }: { on: boolean; label: string }) {
  return (
    <span
      className={cn(
        "rounded border px-1.5 text-[11px] leading-[18px]",
        on
          ? "border-emerald-700/60 bg-emerald-950/60 text-emerald-400"
          : "text-muted-foreground"
      )}
    >
      {label}
    </span>
  )
}

function VendorChip({
  connection,
  muted,
}: {
  connection: ConnectionRead
  muted: boolean
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 text-[11px]",
        muted ? "text-muted-foreground" : "text-foreground"
      )}
    >
      <VendorAvatar connection={connection} size="sm" muted={muted} />
      {connection.name}
    </span>
  )
}

function RowShell({
  icon,
  on,
  name,
  mono,
  description,
  right,
  menu,
}: {
  icon: React.ReactNode
  on: boolean
  name: React.ReactNode
  mono: boolean
  description: string
  right: React.ReactNode
  menu: React.ReactNode
}) {
  return (
    <div className="flex min-h-10 items-center gap-2.5 py-1.5 pl-4 pr-3">
      <span
        className={cn(
          "flex size-[22px] shrink-0 items-center justify-center rounded-[5px] border bg-muted/30",
          !on && "opacity-50"
        )}
      >
        {icon}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={cn(
              "font-medium",
              mono ? "font-mono text-xs" : "text-[12.5px]"
            )}
          >
            {name}
          </span>
          <BuiltInPill />
        </div>
        <p className="truncate text-[11px] text-muted-foreground">
          {description}
        </p>
      </div>
      <div className="flex shrink-0 items-center gap-1.5">{right}</div>
      {menu}
    </div>
  )
}

function RowMenu({
  href,
  label,
  onDetach,
}: {
  href: string | undefined
  label: string
  onDetach?: () => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button size="icon" variant="ghost" className="size-6">
          <MoreHorizontalIcon className="size-4" />
          <span className="sr-only">More</span>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem asChild disabled={!href}>
          {href ? <Link href={href}>{label}</Link> : <span>{label}</span>}
        </DropdownMenuItem>
        <DropdownMenuItem disabled={!onDetach} onSelect={() => onDetach?.()}>
          Detach a copy
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** Render a single built-in skill row with its vendor status and optional connect CTA. */
export function SkillRow({
  workspaceId,
  bundle,
  skill,
  onConnect,
  onDetach,
}: {
  workspaceId: string
  bundle: ContentPackRead
  skill: SkillStatusRead
  onConnect?: (connectionId: string) => void
  onDetach?: (target: DetachTarget) => void
}) {
  const connection = connectionById(bundle, skill.connection)
  const skillId = bundle.install.skill_ids?.[skill.slug]
  const handleDetach =
    skillId && onDetach
      ? () =>
          onDetach({
            resourceType: "skill",
            localId: skillId,
            currentName: skill.slug,
          })
      : undefined
  return (
    <RowShell
      icon={<DiamondIcon className="size-3" />}
      on={skill.active}
      name={skill.slug}
      mono
      description={skill.description}
      right={
        <>
          {connection && (
            <VendorChip connection={connection} muted={!skill.active} />
          )}
          <StatePill
            on={skill.active}
            label={skill.active ? "Active" : "Inactive"}
          />
          {!skill.active && connection && (
            <span className="text-[11px] text-muted-foreground">
              Connect {connection.name}
            </span>
          )}
          {!skill.active && connection && onConnect && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              aria-label={`Connect ${connection.name}`}
              onClick={() => onConnect(connection.id)}
            >
              Connect
            </Button>
          )}
        </>
      }
      menu={
        <RowMenu
          href={
            skillId ? `/workspaces/${workspaceId}/skills/${skillId}` : undefined
          }
          label="Open skill"
          onDetach={handleDetach}
        />
      }
    />
  )
}

function formatCategoryTarget(categoryName: string): string {
  if (categoryName === "SIEM") return "a SIEM"
  if (categoryName === "EDR") return "an EDR"
  return categoryName
}

function agentNotReadyReason(
  agent: AgentStatusRead,
  missingSlotNames: string[]
): string | null {
  if (agent.ready) return null
  if (!agent.installed) return "Not installed"
  const parts: string[] = []
  if (agent.needs_model) {
    parts.push("Needs a model")
  }
  if (missingSlotNames.length > 0) {
    const targets = missingSlotNames.map(formatCategoryTarget).join(" and ")
    parts.push(`Connect ${targets}`)
  }
  return parts.length > 0 ? parts.join(" · ") : null
}

/** Render a single built-in agent row with active vendors, readiness pill, and optional connect CTA. */
export function AgentRow({
  workspaceId,
  bundle,
  agent,
  onConnect,
  onDetach,
}: {
  workspaceId: string
  bundle: ContentPackRead
  agent: AgentStatusRead
  onConnect?: (connectionId: string) => void
  onDetach?: (target: DetachTarget) => void
}) {
  const agentId = bundle.install.agent_ids?.[agent.slug]
  const handleDetach =
    agentId && onDetach
      ? () =>
          onDetach({
            resourceType: "agent_preset",
            localId: agentId,
            currentName: agent.slug,
          })
      : undefined
  const activeConnections = agent.slots
    .flatMap((slot) => slot.active_skills)
    .map((slug) => bundle.skills.find((s) => s.slug === slug)?.connection)
    .map((id) => (id ? connectionById(bundle, id) : undefined))
    .filter((c): c is ConnectionRead => c !== undefined)
  const missing = agentMissingConnections(bundle, agent)
  const missingSlotNames = agent.slots
    .filter((slot) => (agent.missing_slots ?? []).includes(slot.category))
    .map((slot) => slot.category_name)
  const reason = agentNotReadyReason(agent, missingSlotNames)
  return (
    <RowShell
      icon={<MousePointerClickIcon className="size-3" />}
      on={agent.ready}
      name={agent.name}
      mono={false}
      description={agent.description}
      right={
        <>
          {activeConnections.map((connection) => (
            <VendorChip
              key={connection.id}
              connection={connection}
              muted={false}
            />
          ))}
          <StatePill
            on={agent.ready}
            label={agent.ready ? "Ready" : "Not ready"}
          />
          {!agent.ready && reason && (
            <span className="text-[11px] text-muted-foreground">{reason}</span>
          )}
          {!agent.ready && missing.length > 0 && onConnect && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              aria-label={`Connect ${missing[0].name}`}
              onClick={() => onConnect(missing[0].id)}
            >
              Connect
            </Button>
          )}
        </>
      }
      menu={
        <RowMenu
          href={
            agentId ? `/workspaces/${workspaceId}/agents/${agentId}` : undefined
          }
          label="Open agent"
          onDetach={handleDetach}
        />
      }
    />
  )
}

function workflowNotReadyReason(
  bundle: ContentPackRead,
  workflow: WorkflowStatusRead
): string | null {
  if (workflow.ready) return null
  if (workflow.installed === false) return "Not installed"
  const missingNames = (workflow.missing_connections ?? []).map(
    (id) => connectionById(bundle, id)?.name ?? id
  )
  if (missingNames.length > 0) {
    return `Connect ${missingNames.join(" and ")}`
  }
  return null
}

/** Render a single built-in workflow row with readiness, schedule toggle, and detach menu. */
export function WorkflowRow({
  workspaceId,
  bundle,
  workflow,
  onConnect,
  onDetach,
  onToggleSchedule,
  schedulePending = false,
}: {
  workspaceId: string
  bundle: ContentPackRead
  workflow: WorkflowStatusRead
  onConnect?: (connectionId: string) => void
  onDetach?: (target: DetachTarget) => void
  onToggleSchedule?: (
    scheduleId: string,
    nextStatus: "online" | "offline"
  ) => void
  schedulePending?: boolean
}) {
  const workflowId = bundle.install.workflow_ids?.[workflow.alias]
  const handleDetach =
    workflowId && onDetach
      ? () =>
          onDetach({
            resourceType: "workflow",
            localId: workflowId,
            currentName: workflow.alias,
          })
      : undefined
  const requiredConnections = (workflow.requires ?? [])
    .map((id) => connectionById(bundle, id))
    .filter((c): c is ConnectionRead => c !== undefined)
  const missingConnections = (workflow.missing_connections ?? [])
    .map((id) => connectionById(bundle, id))
    .filter((c): c is ConnectionRead => c !== undefined)
  const isReady = workflow.ready === true
  const reason = workflowNotReadyReason(bundle, workflow)
  const primarySchedule = workflow.schedules?.[0]
  const isOnline = workflow.online === true
  const writesTables = workflow.writes_tables ?? []
  const descriptionParts = [
    workflow.description,
    writesTables.length > 0 ? `Writes ${writesTables.join(", ")}` : null,
  ].filter(Boolean)

  return (
    <RowShell
      icon={<WorkflowIcon className="size-3" />}
      on={isReady}
      name={workflow.title}
      mono={false}
      description={descriptionParts.join(" · ")}
      right={
        <>
          {requiredConnections.map((connection) => (
            <VendorChip
              key={connection.id}
              connection={connection}
              muted={!isReady}
            />
          ))}
          <StatePill on={isReady} label={isReady ? "Ready" : "Not ready"} />
          {isReady && primarySchedule && (
            <span
              className={cn(
                "inline-flex items-center gap-1 rounded border px-1.5 text-[11px] leading-[18px]",
                isOnline
                  ? "border-emerald-700/60 bg-emerald-950/60 text-emerald-400"
                  : "text-muted-foreground"
              )}
            >
              <ClockIcon className="size-2.5" />
              {isOnline
                ? formatScheduleCadence(primarySchedule)
                : "Schedule offline"}
            </span>
          )}
          {!isReady && reason && (
            <span className="text-[11px] text-muted-foreground">{reason}</span>
          )}
          {!isReady && missingConnections.length > 0 && onConnect && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              aria-label={`Connect ${missingConnections[0].name}`}
              onClick={() => onConnect(missingConnections[0].id)}
            >
              Connect
            </Button>
          )}
          {isReady && primarySchedule && onToggleSchedule && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              disabled={schedulePending}
              aria-label={
                isOnline
                  ? `Pause schedule for ${workflow.title}`
                  : `Enable schedule for ${workflow.title}`
              }
              onClick={() =>
                onToggleSchedule(
                  primarySchedule.id,
                  isOnline ? "offline" : "online"
                )
              }
            >
              {isOnline ? "Pause schedule" : "Enable schedule"}
            </Button>
          )}
        </>
      }
      menu={
        <RowMenu
          href={
            workflowId
              ? `/workspaces/${workspaceId}/workflows/${workflowId}`
              : undefined
          }
          label="Open workflow"
          onDetach={handleDetach}
        />
      }
    />
  )
}

function collisionKindLabel(resourceType: SyncResourceType): string {
  switch (resourceType) {
    case "skill":
      return "Skill"
    case "agent_preset":
      return "Agent"
    case "table":
      return "Table"
    case "workflow":
      return "Workflow"
    default:
      return resourceType
  }
}

function collisionResourceHref(
  workspaceId: string,
  collision: ResourceCollisionRead
): string | null {
  const base = `/workspaces/${workspaceId}`
  switch (collision.resource_type) {
    case "skill":
      return `${base}/skills/${collision.local_id}`
    case "agent_preset":
      return `${base}/agents/${collision.local_id}`
    case "table":
      return `${base}/tables/${collision.local_id}`
    case "workflow":
      return `${base}/workflows/${collision.local_id}`
    default:
      return null
  }
}

/**
 * Warning banner naming existing workspace resources that collide with reserved
 * content-pack identities, with a Retry install action once renamed.
 */
export function ContentPackCollisionBanner({
  workspaceId,
  collisions,
  canRetry,
  retryPending,
  retryError,
  onRetry,
}: {
  workspaceId: string
  collisions: ResourceCollisionRead[]
  canRetry: boolean
  retryPending: boolean
  retryError: unknown
  onRetry: () => void
}) {
  if (collisions.length === 0) return null
  const errorMessage = retryError ? getApiErrorDetail(retryError) : null
  const hasSkillCollision = collisions.some((c) => c.resource_type === "skill")
  const onlySkillCollisions = collisions.every(
    (c) => c.resource_type === "skill"
  )
  return (
    <div
      role="alert"
      className="flex flex-col gap-2 border-b bg-amber-950/30 px-4 py-3 text-xs"
    >
      <div className="flex items-start gap-2.5">
        <AlertTriangleIcon className="mt-0.5 size-4 shrink-0 text-amber-400" />
        <div className="min-w-0 flex-1 space-y-1">
          <p className="font-medium text-foreground">
            Built-in resources are blocked by a name conflict
          </p>
          <p className="text-muted-foreground">
            {onlySkillCollisions ? (
              <>
                Remove the conflicting{" "}
                {collisions.length === 1 ? "skill" : "skills"} below, then retry
                install. Renaming a skill does not change its slug.
              </>
            ) : hasSkillCollision ? (
              <>
                Remove conflicting skills (renaming a skill does not change its
                slug) and rename or remove the other conflicting workspace
                resources below, then retry install.
              </>
            ) : (
              <>
                Rename or remove the conflicting workspace{" "}
                {collisions.length === 1 ? "resource" : "resources"} below, then
                retry install.
              </>
            )}
          </p>
          <ul className="flex flex-wrap gap-1.5 pt-1">
            {collisions.map((collision) => {
              const href = collisionResourceHref(workspaceId, collision)
              const label = `${collisionKindLabel(collision.resource_type)}: ${collision.identity}`
              const isSkill = collision.resource_type === "skill"
              return (
                <li
                  key={`${collision.resource_type}:${collision.local_id}`}
                  className="inline-flex items-center gap-1.5 rounded border border-amber-700/50 bg-background/60 px-2 py-0.5 text-[11px]"
                >
                  <span className="text-muted-foreground">
                    {collisionKindLabel(collision.resource_type)}
                  </span>
                  <span className="font-mono font-medium text-foreground">
                    {collision.identity}
                  </span>
                  {href && (
                    <Link
                      href={href}
                      aria-label={
                        isSkill ? `Open ${label} to delete` : `Open ${label}`
                      }
                      className="text-amber-300 underline-offset-2 hover:underline"
                    >
                      {isSkill ? "Open to delete" : "Open"}
                    </Link>
                  )}
                </li>
              )
            })}
          </ul>
          {errorMessage && <p className="text-destructive">{errorMessage}</p>}
        </div>
        {canRetry && (
          <Button
            size="sm"
            variant="outline"
            className="h-7 shrink-0 px-2.5 text-xs"
            disabled={retryPending}
            onClick={onRetry}
          >
            {retryPending ? "Retrying..." : "Retry install"}
          </Button>
        )}
      </div>
    </div>
  )
}

/** Return all manifest connections referenced by an agent's slots. */
export function connectionsUsedBy(
  bundle: ContentPackRead,
  agent: AgentStatusRead
): ConnectionRead[] {
  return agent.slots
    .flatMap((slot) => slot.connections)
    .map((name) => connectionByName(bundle, name))
    .filter((c): c is ConnectionRead => c !== undefined)
}

/** Render a section header strip inside built-in resource lists. */
export function SectionHeader({
  title,
  detail,
}: {
  title: string
  detail?: string
}) {
  return (
    <div className="flex items-center gap-2 border-y bg-muted/20 px-4 py-1.5 text-xs">
      <span className="font-medium">{title}</span>
      {detail && (
        <span className="text-[11px] text-muted-foreground">{detail}</span>
      )}
    </div>
  )
}
