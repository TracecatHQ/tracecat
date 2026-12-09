"use client"

import {
  CircleCheckIcon,
  CircleDashedIcon,
  ClockIcon,
  type LucideIcon,
  MessageSquareIcon,
  MoreHorizontalIcon,
  MousePointerClickIcon,
  PlugIcon,
  PyramidIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  AgentStatusRead,
  ConnectionRead,
  ContentPackRead,
  SkillStatusRead,
  SyncResourceType,
  WorkflowStatusRead,
} from "@/client"
import { getIcon, getIconSource } from "@/components/icons"
import { BuiltinWebhookDialog } from "@/components/onboarding/builtin-webhook-dialog"
import {
  agentReadiness,
  type BuiltinReadiness,
  connectionById,
  formatScheduleCadence,
  skillReadiness,
  type TurnsOnItem,
  tryAgentHref,
  vendorInitials,
  workflowPrimarySchedule,
  workflowReadiness,
} from "@/components/onboarding/setup-tracecat-model"
import { TRIGGER_KIND_ICONS } from "@/components/triggers/trigger-kind-icons"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useWebhook } from "@/lib/hooks"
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

function StatusIcon({ on, label }: { on: boolean; label: string }) {
  const Icon = on ? CircleCheckIcon : CircleDashedIcon
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            role="img"
            aria-label={label}
            className="flex size-5 shrink-0 items-center justify-center"
          >
            <Icon
              className={cn(
                "size-4",
                on ? "text-green-600" : "text-muted-foreground"
              )}
            />
          </span>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

function ReadinessStatus({
  readiness,
  showSchedule = true,
}: {
  readiness: BuiltinReadiness
  showSchedule?: boolean
}) {
  const label = readiness.reason
    ? `${readiness.label} · ${readiness.reason}`
    : readiness.label
  return (
    <>
      <StatusIcon on={readiness.on} label={label} />
      {showSchedule && readiness.schedule && (
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                role="img"
                aria-label={readiness.schedule}
                className="flex size-5 shrink-0 items-center justify-center"
              >
                <ClockIcon
                  className={cn(
                    "size-4",
                    readiness.schedule === "Schedule offline"
                      ? "text-muted-foreground"
                      : "text-foreground"
                  )}
                />
              </span>
            </TooltipTrigger>
            <TooltipContent>{readiness.schedule}</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      )}
    </>
  )
}

function RowIconAction({
  icon: Icon,
  label,
  ariaLabel,
  onClick,
  disabled,
}: {
  icon: LucideIcon
  label: string
  ariaLabel: string
  onClick: React.MouseEventHandler<HTMLButtonElement>
  disabled?: boolean
}) {
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            className="size-6 p-0 text-muted-foreground transition-opacity hover:text-foreground group-hover/row:opacity-100 focus-visible:opacity-100 opacity-0"
            aria-label={ariaLabel}
            disabled={disabled}
            onClick={onClick}
          >
            <Icon className="size-4" />
          </Button>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

function TriggerStateAction({
  icon: Icon,
  on,
  label,
  ariaLabel,
  onClick,
  disabled,
  button = false,
}: {
  icon: LucideIcon
  on: boolean
  label: string
  ariaLabel: string
  onClick?: React.MouseEventHandler<HTMLButtonElement>
  disabled?: boolean
  button?: boolean
}) {
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          {button ? (
            <Button
              variant="ghost"
              size="icon"
              className={cn(
                "size-6 p-0",
                on
                  ? "text-foreground"
                  : "text-muted-foreground hover:text-foreground"
              )}
              aria-label={ariaLabel}
              disabled={disabled}
              onClick={onClick}
            >
              <Icon className="size-4" />
            </Button>
          ) : (
            <span
              role="img"
              aria-label={ariaLabel}
              className="flex size-6 shrink-0 items-center justify-center"
            >
              <Icon
                className={cn(
                  "size-4",
                  on ? "text-foreground" : "text-muted-foreground"
                )}
              />
            </span>
          )}
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

function ConnectAction({
  readiness,
  onConnect,
}: {
  readiness: BuiltinReadiness
  onConnect?: (connectionId: string) => void
}) {
  const { connect } = readiness
  if (!connect || !onConnect) return null
  return (
    <RowIconAction
      icon={PlugIcon}
      label={connect.label}
      ariaLabel={`Connect ${connect.connectionName}`}
      onClick={(event) => {
        event.stopPropagation()
        onConnect(connect.connectionId)
      }}
    />
  )
}

/**
 * Readiness icon, schedule state, hint and connect action for one built-in
 * resource, as used on the Agents, Skills and Workflows pages.
 */
export function ReadinessParts({
  readiness,
  onConnect,
}: {
  readiness: BuiltinReadiness
  onConnect?: (connectionId: string) => void
}) {
  return (
    <>
      <ReadinessStatus readiness={readiness} />
      <ConnectAction readiness={readiness} onConnect={onConnect} />
    </>
  )
}

const RESOURCE_GRID_COLUMNS =
  "96px minmax(200px, 1fr) minmax(200px, 1.5fr) 200px 72px 72px 64px"

/** Column headers for the built-in resources table. */
export function ResourceTableHeader() {
  return (
    <div
      role="row"
      className="sticky top-0 z-10 grid h-8 items-center gap-x-3 border-b bg-background pl-4 pr-3 text-xs font-medium text-muted-foreground"
      style={{ gridTemplateColumns: RESOURCE_GRID_COLUMNS }}
    >
      <div role="columnheader">Type</div>
      <div role="columnheader">Name</div>
      <div role="columnheader">Description</div>
      <div role="columnheader">Integrations</div>
      <div role="columnheader">Status</div>
      <div role="columnheader">Triggers</div>
      <div role="columnheader" className="text-right">
        Actions
      </div>
    </div>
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
        "inline-flex items-center gap-1.5 text-xs",
        muted ? "text-muted-foreground" : "text-foreground"
      )}
    >
      <VendorAvatar connection={connection} size="md" muted={muted} />
      {connection.name}
    </span>
  )
}

function RowShell({
  icon,
  on,
  name,
  slug,
  description,
  type,
  vendors,
  triggers,
  status,
  action,
  menu,
}: {
  icon: React.ReactNode
  on: boolean
  name: string
  slug: string
  description: string
  type: string
  vendors: React.ReactNode
  triggers?: React.ReactNode
  status: React.ReactNode
  action: React.ReactNode
  menu: React.ReactNode
}) {
  return (
    <div
      role="row"
      className="group/row grid min-h-11 items-center gap-x-3 border-b py-2 pl-4 pr-3"
      style={{ gridTemplateColumns: RESOURCE_GRID_COLUMNS }}
    >
      <div role="cell" className="flex min-w-0 items-center gap-2">
        <span
          className={cn(
            "flex size-[22px] shrink-0 items-center justify-center text-muted-foreground",
            !on && "opacity-50"
          )}
        >
          {icon}
        </span>
        <span className="truncate text-xs text-muted-foreground">{type}</span>
      </div>
      <div role="cell" className="flex min-w-0">
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="truncate text-[12.5px] font-medium">{name}</span>
            </TooltipTrigger>
            <TooltipContent side="bottom" align="start" className="font-mono">
              {slug}
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
      </div>
      <div
        role="cell"
        className="truncate text-xs text-muted-foreground"
        title={description}
      >
        {description}
      </div>
      <div role="cell" className="flex min-w-0 flex-wrap items-center gap-1.5">
        {vendors}
      </div>
      <div role="cell" className="flex min-w-0 flex-wrap items-center gap-1.5">
        {status}
      </div>
      <div role="cell" className="flex items-center gap-1">
        {triggers}
      </div>
      <div role="cell" className="flex items-center justify-end gap-1">
        {action}
        {menu}
      </div>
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
  const readiness = skillReadiness(bundle, skill, !!onConnect)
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
      icon={<PyramidIcon className="size-4" />}
      on={skill.active}
      name={skill.title ?? skill.slug}
      slug={skill.slug}
      description={skill.description}
      type="Skill"
      vendors={
        connection && (
          <VendorChip connection={connection} muted={!skill.active} />
        )
      }
      triggers={null}
      status={<ReadinessStatus readiness={readiness} />}
      action={<ConnectAction readiness={readiness} onConnect={onConnect} />}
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

/** Render a single built-in agent row with active vendors and optional connect action. */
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
  const readiness = agentReadiness(bundle, agent, !!onConnect)
  return (
    <RowShell
      icon={<MousePointerClickIcon className="size-4" />}
      on={agent.ready}
      name={agent.name}
      slug={agent.slug}
      description={agent.description}
      type="Agent"
      vendors={activeConnections.map((connection) => (
        <VendorChip key={connection.id} connection={connection} muted={false} />
      ))}
      triggers={null}
      status={<ReadinessStatus readiness={readiness} />}
      action={<ConnectAction readiness={readiness} onConnect={onConnect} />}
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

/** Render a single built-in workflow row with readiness, schedule toggle, and detach menu. */
export function WorkflowRow({
  workspaceId,
  bundle,
  workflow,
  onConnect,
  onDetach,
  onToggleSchedule,
  schedulePending = false,
  canReadWebhook = false,
  readOnly = false,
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
  canReadWebhook?: boolean
  readOnly?: boolean
}) {
  const [webhookDialogOpen, setWebhookDialogOpen] = useState(false)
  const workflowId = bundle.install.workflow_ids?.[workflow.alias]
  const {
    data: webhook,
    isLoading: webhookLoading,
    isError: webhookError,
  } = useWebhook(workspaceId, workflowId ?? "", {
    enabled: Boolean(workflowId && canReadWebhook),
  })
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
  const isReady = workflow.ready === true
  const isOnline = workflow.online === true
  const primarySchedule = workflowPrimarySchedule(workflow)
  const readiness = workflowReadiness(bundle, workflow, !!onConnect)
  const writesTables = workflow.writes_tables ?? []
  const descriptionParts = [
    workflow.description,
    writesTables.length > 0 ? `Writes ${writesTables.join(", ")}` : null,
  ].filter(Boolean)
  const handleToggleSchedule =
    isReady && primarySchedule && onToggleSchedule
      ? (event: React.MouseEvent<HTMLButtonElement>) => {
          event.stopPropagation()
          onToggleSchedule(primarySchedule.id, isOnline ? "offline" : "online")
        }
      : undefined
  const scheduleStatus = isOnline ? "Active" : "Paused"
  const scheduleAction = isOnline ? "pause" : "enable"
  let scheduleLabel = ""
  if (primarySchedule) {
    scheduleLabel = `${formatScheduleCadence(primarySchedule)} · ${scheduleStatus}`
    if (handleToggleSchedule) {
      scheduleLabel += ` · Click to ${scheduleAction}`
    }
  }
  let scheduleAriaLabel = scheduleLabel
  if (primarySchedule && handleToggleSchedule) {
    scheduleAriaLabel = isOnline
      ? `Pause schedule for ${workflow.title}`
      : `Enable schedule for ${workflow.title}`
  }
  const canConfigureWebhook = Boolean(workflowId && canReadWebhook)
  const webhookOn = webhook?.status === "online"
  let webhookLabel = "Webhook unavailable"
  if (webhook) {
    webhookLabel = `Webhook ${webhookOn ? "on" : "off"}`
  } else if (webhookLoading) {
    webhookLabel = "Loading webhook"
  }

  return (
    <>
      <RowShell
        icon={<WorkflowIcon className="size-4" />}
        on={isReady}
        name={workflow.title}
        slug={workflow.alias}
        description={descriptionParts.join(" · ")}
        type="Workflow"
        vendors={requiredConnections.map((connection) => (
          <VendorChip
            key={connection.id}
            connection={connection}
            muted={!isReady}
          />
        ))}
        triggers={
          <>
            {primarySchedule && scheduleLabel && (
              <TriggerStateAction
                icon={TRIGGER_KIND_ICONS.schedule}
                on={isOnline}
                label={scheduleLabel}
                ariaLabel={scheduleAriaLabel}
                disabled={schedulePending}
                onClick={handleToggleSchedule}
                button={Boolean(handleToggleSchedule)}
              />
            )}
            {canConfigureWebhook && (
              <TriggerStateAction
                icon={TRIGGER_KIND_ICONS.webhook}
                on={webhookOn}
                label={webhookLabel}
                ariaLabel={`Webhook for ${workflow.title}`}
                disabled={webhookLoading || !webhook || webhookError}
                onClick={
                  webhook
                    ? (event) => {
                        event.stopPropagation()
                        setWebhookDialogOpen(true)
                      }
                    : undefined
                }
                button
              />
            )}
          </>
        }
        status={<ReadinessStatus readiness={readiness} showSchedule={false} />}
        action={<ConnectAction readiness={readiness} onConnect={onConnect} />}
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
      {canConfigureWebhook && workflowId && webhook && (
        <BuiltinWebhookDialog
          open={webhookDialogOpen}
          onOpenChange={setWebhookDialogOpen}
          workflowTitle={workflow.title}
          workflowId={workflowId}
          webhook={webhook}
          readOnly={readOnly}
        />
      )}
    </>
  )
}

const ACTIVATED_GRID_COLUMNS = "96px minmax(0, 1fr) minmax(0, 200px) 56px 28px"

/** Render the resources activated in Getting started or after connecting a tool. */
export function ActivatedResourceRows({
  workspaceId,
  bundle,
  items,
}: {
  workspaceId: string
  bundle: ContentPackRead
  items: TurnsOnItem[]
}) {
  const agents = items.flatMap((item) => {
    if (item.kind !== "agent") return []
    const agent = bundle.agents.find(
      (candidate) => candidate.slug === item.agent.slug
    )
    return agent ? [agent] : []
  })
  const workflows = items.flatMap((item) => {
    if (item.kind !== "workflow") return []
    const workflow = bundle.workflows.find(
      (candidate) => candidate.alias === item.workflow.alias
    )
    return workflow ? [workflow] : []
  })
  const skills = items.flatMap((item) => {
    if (item.kind !== "skill") return []
    const skill = bundle.skills.find(
      (candidate) => candidate.slug === item.skill.slug
    )
    return skill ? [skill] : []
  })

  if (agents.length + workflows.length + skills.length === 0) return null

  return (
    <div role="table" aria-label="Activated resources" className="w-full">
      <div role="rowgroup">
        <div
          role="row"
          className="grid h-8 items-center gap-x-3 border-b pl-4 pr-3 text-xs font-medium text-muted-foreground"
          style={{ gridTemplateColumns: ACTIVATED_GRID_COLUMNS }}
        >
          <div role="columnheader">Type</div>
          <div role="columnheader">Name</div>
          <div role="columnheader">Integrations</div>
          <div role="columnheader">Status</div>
          <div role="columnheader" aria-hidden="true" />
        </div>
      </div>
      <div role="rowgroup">
        {agents.map((agent) => {
          const readiness = agentReadiness(bundle, agent, false)
          const agentId = bundle.install.agent_ids?.[agent.slug]
          const activeConnections = agent.slots
            .flatMap((slot) => slot.active_skills)
            .map(
              (slug) =>
                bundle.skills.find((skill) => skill.slug === slug)?.connection
            )
            .map((id) => (id ? connectionById(bundle, id) : undefined))
            .filter(
              (connection): connection is ConnectionRead =>
                connection !== undefined
            )
          let tryHref: string | undefined
          if (agent.ready && agentId) {
            tryHref = tryAgentHref(workspaceId, agentId, agent.starter_prompt)
          }
          return (
            <div
              key={agent.slug}
              role="row"
              className="group/row grid min-h-10 items-center gap-x-3 border-b py-1.5 pl-4 pr-3"
              style={{ gridTemplateColumns: ACTIVATED_GRID_COLUMNS }}
            >
              <div role="cell" className="flex min-w-0 items-center gap-2">
                <span className="flex size-[22px] shrink-0 items-center justify-center text-muted-foreground">
                  <MousePointerClickIcon className="size-4" />
                </span>
                <span className="truncate text-xs text-muted-foreground">
                  Agent
                </span>
              </div>
              <div role="cell" className="min-w-0">
                <span className="text-[12.5px] font-medium">{agent.name}</span>
                <p className="truncate text-[11px] text-muted-foreground">
                  {agent.description}
                </p>
              </div>
              <div
                role="cell"
                className="flex min-w-0 flex-wrap items-center gap-1.5"
              >
                {activeConnections.map((connection) => (
                  <VendorChip
                    key={connection.id}
                    connection={connection}
                    muted={false}
                  />
                ))}
              </div>
              <div role="cell" className="flex min-w-0 items-center gap-1.5">
                <ReadinessStatus readiness={readiness} showSchedule={false} />
              </div>
              <div role="cell" className="flex items-center justify-end">
                {tryHref && (
                  <TooltipProvider>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          asChild
                          variant="ghost"
                          size="icon"
                          className="size-6 p-0 text-muted-foreground transition-opacity hover:text-foreground group-hover/row:opacity-100 focus-visible:opacity-100 opacity-0"
                        >
                          <Link href={tryHref} aria-label={`Try ${agent.name}`}>
                            <MessageSquareIcon className="size-4" />
                            <span className="sr-only">Try {agent.name}</span>
                          </Link>
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Try {agent.name}</TooltipContent>
                    </Tooltip>
                  </TooltipProvider>
                )}
              </div>
            </div>
          )
        })}
        {workflows.map((workflow) => {
          const readiness = workflowReadiness(bundle, workflow, false)
          const requiredConnections = (workflow.requires ?? [])
            .map((id) => connectionById(bundle, id))
            .filter(
              (connection): connection is ConnectionRead =>
                connection !== undefined
            )
          const writesTables = workflow.writes_tables ?? []
          const description = [
            workflow.description,
            writesTables.length > 0
              ? `Writes ${writesTables.join(", ")}`
              : null,
          ]
            .filter(Boolean)
            .join(" · ")
          return (
            <div
              key={workflow.alias}
              role="row"
              className="group/row grid min-h-10 items-center gap-x-3 border-b py-1.5 pl-4 pr-3"
              style={{ gridTemplateColumns: ACTIVATED_GRID_COLUMNS }}
            >
              <div role="cell" className="flex min-w-0 items-center gap-2">
                <span className="flex size-[22px] shrink-0 items-center justify-center text-muted-foreground">
                  <WorkflowIcon className="size-4" />
                </span>
                <span className="truncate text-xs text-muted-foreground">
                  Workflow
                </span>
              </div>
              <div role="cell" className="min-w-0">
                <span className="text-[12.5px] font-medium">
                  {workflow.title}
                </span>
                <p className="truncate text-[11px] text-muted-foreground">
                  {description}
                </p>
              </div>
              <div
                role="cell"
                className="flex min-w-0 flex-wrap items-center gap-1.5"
              >
                {requiredConnections.map((connection) => (
                  <VendorChip
                    key={connection.id}
                    connection={connection}
                    muted={false}
                  />
                ))}
              </div>
              <div role="cell" className="flex min-w-0 items-center gap-1.5">
                <ReadinessStatus readiness={readiness} showSchedule={false} />
              </div>
              <div role="cell" />
            </div>
          )
        })}
        {skills.map((skill) => {
          const readiness = skillReadiness(bundle, skill, false)
          const connection = connectionById(bundle, skill.connection)
          return (
            <div
              key={skill.slug}
              role="row"
              className="group/row grid min-h-10 items-center gap-x-3 border-b py-1.5 pl-4 pr-3"
              style={{ gridTemplateColumns: ACTIVATED_GRID_COLUMNS }}
            >
              <div role="cell" className="flex min-w-0 items-center gap-2">
                <span className="flex size-[22px] shrink-0 items-center justify-center text-muted-foreground">
                  <PyramidIcon className="size-4" />
                </span>
                <span className="truncate text-xs text-muted-foreground">
                  Skill
                </span>
              </div>
              <div role="cell" className="min-w-0">
                <span
                  className={cn(
                    "font-medium",
                    skill.title ? "text-[12.5px]" : "font-mono text-xs"
                  )}
                >
                  {skill.title ?? skill.slug}
                </span>
                <p className="truncate text-[11px] text-muted-foreground">
                  {skill.description}
                </p>
              </div>
              <div
                role="cell"
                className="flex min-w-0 flex-wrap items-center gap-1.5"
              >
                {connection && (
                  <VendorChip connection={connection} muted={false} />
                )}
              </div>
              <div role="cell" className="flex min-w-0 items-center gap-1.5">
                <ReadinessStatus readiness={readiness} showSchedule={false} />
              </div>
              <div role="cell" />
            </div>
          )
        })}
      </div>
    </div>
  )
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
