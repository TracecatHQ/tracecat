"use client"

import {
  BotIcon,
  DiamondIcon,
  LockIcon,
  MoreHorizontalIcon,
} from "lucide-react"
import Link from "next/link"
import type {
  AgentStatusRead,
  BuiltinBundleRead,
  ConnectionRead,
  SkillStatusRead,
} from "@/client"
import {
  agentMissingConnections,
  connectionById,
  connectionByName,
  vendorColor,
  vendorInitials,
} from "@/components/onboarding/setup-tracecat-model"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"

export function VendorAvatar({
  connection,
  size = "md",
  muted = false,
}: {
  connection: ConnectionRead
  size?: "sm" | "md" | "lg"
  muted?: boolean
}) {
  return (
    <span
      className={cn(
        "flex shrink-0 items-center justify-center rounded font-semibold text-white",
        size === "sm" && "size-4 text-[8px]",
        size === "md" && "size-5 text-[9px]",
        size === "lg" && "size-7 text-[11px]",
        muted && "opacity-50"
      )}
      style={{ backgroundColor: vendorColor(connection.id) }}
      aria-hidden="true"
    >
      {vendorInitials(connection)}
    </span>
  )
}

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

function RowMenu({ href, label }: { href: string | undefined; label: string }) {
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
        <DropdownMenuItem disabled>Detach a copy</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function SkillRow({
  workspaceId,
  bundle,
  skill,
  onConnect,
}: {
  workspaceId: string
  bundle: BuiltinBundleRead
  skill: SkillStatusRead
  onConnect: (connectionId: string) => void
}) {
  const connection = connectionById(bundle, skill.connection)
  const installed = bundle.install.skill_slugs?.includes(skill.slug) ?? false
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
          <StatePill on={skill.active} label={skill.active ? "On" : "Off"} />
          {!skill.active && connection && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              onClick={() => onConnect(connection.id)}
            >
              Connect {connection.name}
            </Button>
          )}
        </>
      }
      menu={
        <RowMenu
          href={
            installed
              ? `/workspaces/${workspaceId}/skills/library/tracecat/${skill.slug}`
              : undefined
          }
          label="Open skill"
        />
      }
    />
  )
}

export function AgentRow({
  workspaceId,
  bundle,
  agent,
  onConnect,
}: {
  workspaceId: string
  bundle: BuiltinBundleRead
  agent: AgentStatusRead
  onConnect: (connectionId: string) => void
}) {
  const agentId = bundle.install.agent_ids?.[agent.slug]
  const activeConnections = agent.slots
    .flatMap((slot) => slot.active_skills)
    .map((slug) => bundle.skills.find((s) => s.slug === slug)?.connection)
    .map((id) => (id ? connectionById(bundle, id) : undefined))
    .filter((c): c is ConnectionRead => c !== undefined)
  const missing = agentMissingConnections(bundle, agent)
  const missingSlotNames = agent.slots
    .filter((slot) => (agent.missing_slots ?? []).includes(slot.category))
    .map((slot) => slot.category_name)
  const status = agent.ready
    ? "Ready"
    : !agent.installed
      ? "Not installed"
      : missingSlotNames.length > 0
        ? `Needs ${missingSlotNames.join(" and ")}`
        : "Needs a model"
  return (
    <RowShell
      icon={<BotIcon className="size-3" />}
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
          <StatePill on={agent.ready} label={agent.ready ? "Ready" : "Off"} />
          {!agent.ready && missing.length > 0 && (
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2.5 text-xs"
              title={status}
              onClick={() => onConnect(missing[0].id)}
            >
              {missing.length === 1
                ? `Connect ${missing[0].name}`
                : `Connect ${missingSlotNames.join(" + ")}`}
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
        />
      }
    />
  )
}

export function connectionsUsedBy(
  bundle: BuiltinBundleRead,
  agent: AgentStatusRead
): ConnectionRead[] {
  return agent.slots
    .flatMap((slot) => slot.connections)
    .map((name) => connectionByName(bundle, name))
    .filter((c): c is ConnectionRead => c !== undefined)
}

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
