"use client"

import { ChevronDownIcon, SearchIcon } from "lucide-react"
import { useState } from "react"
import type { ContentPackRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  AgentRow,
  SkillRow,
} from "@/components/onboarding/builtin-resource-rows"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import {
  contentPackCounts,
  pluralize,
} from "@/components/onboarding/setup-tracecat-model"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useContentPack, useInstallContentPack } from "@/hooks/use-content-pack"
import { useAppInfo } from "@/lib/hooks"
import { cn } from "@/lib/utils"

type Kind = "skills" | "agents"
type StatusFilter = "all" | "active" | "inactive"

/** Full-page catalog of built-in content-pack agents and skills for a workspace. */
export function BuiltinResourcesPage({ workspaceId }: { workspaceId: string }) {
  const { contentPack, contentPackLoading, contentPackError } =
    useContentPack(workspaceId)
  if (contentPackLoading) return <CenteredSpinner />
  if (contentPackError || !contentPack) {
    return (
      <div className="container py-8">
        <AlertNotification
          level="error"
          message="Could not load built-in resources."
        />
      </div>
    )
  }
  return <ResourcesView workspaceId={workspaceId} bundle={contentPack} />
}

function ResourcesView({
  workspaceId,
  bundle,
}: {
  workspaceId: string
  bundle: ContentPackRead
}) {
  const setup = useSetupTracecat()
  const { appInfo, appInfoIsLoading } = useAppInfo()
  const ossSetupEnabled =
    !appInfoIsLoading && appInfo?.ee_multi_tenant === false
  const canCreateAgents = useScopeCheck("agent:create")
  const canUpdateAgents = useScopeCheck("agent:update")
  const canCreateTables = useScopeCheck("table:create")
  const canCreateSecrets = useScopeCheck("secret:create")
  const canUpdateSecrets = useScopeCheck("secret:update")
  const canCreateVariables = useScopeCheck("variable:create")
  const canUpdateVariables = useScopeCheck("variable:update")
  const canInstallResources =
    canCreateAgents === true &&
    canUpdateAgents === true &&
    canCreateTables === true
  const canConnectTools =
    ossSetupEnabled &&
    canCreateSecrets === true &&
    canUpdateSecrets === true &&
    canCreateVariables === true &&
    canUpdateVariables === true
  const { installContentPack, installPending, installError } =
    useInstallContentPack(workspaceId)
  const [query, setQuery] = useState("")
  const [kind, setKind] = useState<Kind | null>(null)
  const [status, setStatus] = useState<StatusFilter>("all")
  const [vendor, setVendor] = useState("all")
  const [collapsed, setCollapsed] = useState<Set<Kind>>(new Set())
  const counts = contentPackCounts(bundle)

  const needle = query.trim().toLowerCase()
  const skills = bundle.skills.filter(
    (skill) =>
      (!needle ||
        skill.slug.includes(needle) ||
        skill.description.toLowerCase().includes(needle)) &&
      (status === "all" || (status === "active") === skill.active) &&
      (vendor === "all" || skill.connection === vendor)
  )
  const agents = bundle.agents.filter((agent) => {
    const vendors = agent.slots.flatMap((slot) => slot.connections)
    const vendorName = bundle.connections.find((c) => c.id === vendor)?.name
    return (
      (!needle ||
        agent.name.toLowerCase().includes(needle) ||
        agent.description.toLowerCase().includes(needle)) &&
      (status === "all" || (status === "active") === agent.ready) &&
      (vendor === "all" || (vendorName && vendors.includes(vendorName)))
    )
  })
  const showSkills = kind !== "agents"
  const showAgents = kind !== "skills"
  const total = bundle.skills.length + bundle.agents.length

  function toggleSection(section: Kind) {
    setCollapsed((current) => {
      const next = new Set(current)
      if (next.has(section)) next.delete(section)
      else next.add(section)
      return next
    })
  }

  const onConnect = canConnectTools
    ? (connectionId: string) => setup.open("tools", connectionId)
    : undefined

  return (
    <div className="flex size-full flex-col overflow-hidden">
      <div className="flex items-center gap-2 border-b px-4 py-2">
        <h1 className="flex-1 text-sm font-semibold">Resources</h1>
        {canConnectTools && (
          <Button
            size="sm"
            variant="outline"
            onClick={() => setup.open("tools")}
          >
            Connect tools
          </Button>
        )}
        <Tooltip>
          <TooltipTrigger asChild>
            <span>
              <Button size="sm" variant="outline" disabled>
                Detached copies
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent>
            Coming with locked built-in resources.
          </TooltipContent>
        </Tooltip>
      </div>
      <div className="flex items-center gap-2 border-b px-4 py-2">
        <SearchIcon className="size-3.5 text-muted-foreground" />
        <input
          aria-label="Search resources"
          className="flex-1 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Search resources..."
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <span className="text-xs text-muted-foreground">
          {pluralize(total, "resource")} · built in
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-2 border-b px-4 py-2">
        <div className="flex rounded-md border text-xs">
          <KindTab
            active={kind === "skills"}
            label="Skills"
            detail={`${counts.skillsActive}/${bundle.skills.length} active`}
            onClick={() => setKind(kind === "skills" ? null : "skills")}
          />
          <KindTab
            active={kind === "agents"}
            label="Agents"
            detail={`${counts.agentsReady}/${bundle.agents.length} ready`}
            onClick={() => setKind(kind === "agents" ? null : "agents")}
          />
        </div>
        <Select
          value={status}
          onValueChange={(value) => setStatus(value as StatusFilter)}
        >
          <SelectTrigger className="h-8 w-44 text-xs">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All statuses</SelectItem>
            <SelectItem value="active">Active or ready</SelectItem>
            <SelectItem value="inactive">Inactive or not ready</SelectItem>
          </SelectContent>
        </Select>
        <Select value={vendor} onValueChange={setVendor}>
          <SelectTrigger className="h-8 w-44 text-xs">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All integrations</SelectItem>
            {bundle.connections.map((connection) => (
              <SelectItem key={connection.id} value={connection.id}>
                {connection.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      {!bundle.install.installed && ossSetupEnabled && canInstallResources && (
        <div className="flex items-center gap-3 border-b bg-indigo-950/30 px-4 py-2.5">
          <p className="flex-1 text-xs">
            These built-in resources aren&apos;t in this workspace yet.
            {installError && (
              <span className="block text-destructive">
                {installError.message}
              </span>
            )}
          </p>
          <Button
            size="sm"
            disabled={installPending}
            onClick={() => installContentPack()}
          >
            {installPending ? "Adding..." : "Add built-in resources"}
          </Button>
        </div>
      )}
      <div className="flex-1 overflow-y-auto">
        {showAgents && (
          <Section
            title="Agents"
            detail={`${counts.agentsReady}/${bundle.agents.length} ready`}
            collapsed={collapsed.has("agents")}
            onToggle={() => toggleSection("agents")}
          >
            {agents.map((agent) => (
              <AgentRow
                key={agent.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                agent={agent}
                onConnect={onConnect}
              />
            ))}
          </Section>
        )}
        {showSkills && (
          <Section
            title="Skills"
            detail={`${counts.skillsActive}/${bundle.skills.length} active`}
            collapsed={collapsed.has("skills")}
            onToggle={() => toggleSection("skills")}
          >
            {skills.map((skill) => (
              <SkillRow
                key={skill.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                skill={skill}
                onConnect={onConnect}
              />
            ))}
          </Section>
        )}
        <p className="px-4 py-3 text-xs text-muted-foreground">
          Built-in resources come from the Tracecat content pack (v
          {bundle.version}). Locking, upgrades and detached copies come later.
        </p>
      </div>
    </div>
  )
}

function KindTab({
  active,
  label,
  detail,
  onClick,
}: {
  active: boolean
  label: string
  detail: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "px-2.5 py-1 first:rounded-l-md last:rounded-r-md",
        active ? "bg-muted text-foreground" : "text-muted-foreground"
      )}
    >
      {label} <span className="text-muted-foreground">{detail}</span>
    </button>
  )
}

function Section({
  title,
  detail,
  collapsed,
  onToggle,
  children,
}: {
  title: string
  detail: string
  collapsed: boolean
  onToggle: () => void
  children: React.ReactNode
}) {
  return (
    <div>
      <button
        type="button"
        className="flex w-full items-center gap-2 border-b px-4 py-1.5 text-left text-xs"
        onClick={onToggle}
      >
        <ChevronDownIcon
          className={cn(
            "size-3 text-muted-foreground transition-transform",
            collapsed && "-rotate-90"
          )}
        />
        <span className="font-medium">{title}</span>
        <span className="text-muted-foreground">{detail}</span>
      </button>
      {!collapsed && <div className="divide-y border-b">{children}</div>}
    </div>
  )
}
