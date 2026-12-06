"use client"

import {
  ChevronDownIcon,
  DiamondIcon,
  ExternalLinkIcon,
  MousePointerClickIcon,
  SearchIcon,
  TableIcon,
  UnlinkIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  ContentPackRead,
  DetachedCopyRead,
  SyncResourceType,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { DetachDialog } from "@/components/managed/detach-dialog"
import { AlertNotification } from "@/components/notifications"
import {
  AgentRow,
  ContentPackCollisionBanner,
  type DetachTarget,
  SkillRow,
  WorkflowRow,
} from "@/components/onboarding/builtin-resource-rows"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import {
  contentPackCounts,
  pluralize,
} from "@/components/onboarding/setup-tracecat-model"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  useContentPack,
  useInstallContentPack,
  useSetWorkflowScheduleStatus,
} from "@/hooks/use-content-pack"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { getApiErrorDetail } from "@/lib/errors"
import { useAppInfo } from "@/lib/hooks"
import { cn } from "@/lib/utils"

type Kind = "skills" | "agents" | "workflows"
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
  const canCreateWorkflows = useScopeCheck("workflow:create")
  const canUpdateSchedules = useScopeCheck("schedule:update") === true
  const canCreateSecrets = useScopeCheck("secret:create")
  const canUpdateSecrets = useScopeCheck("secret:update")
  const canCreateVariables = useScopeCheck("variable:create")
  const canUpdateVariables = useScopeCheck("variable:update")
  const canDetach = useScopeCheck("workspace:update") === true
  const canInstallResources =
    canCreateAgents === true &&
    canUpdateAgents === true &&
    canCreateTables === true &&
    canCreateWorkflows === true
  const canConnectTools =
    ossSetupEnabled &&
    canCreateSecrets === true &&
    canUpdateSecrets === true &&
    canCreateVariables === true &&
    canUpdateVariables === true
  const { installContentPack, installPending, installError } =
    useInstallContentPack(workspaceId)
  const { setWorkflowScheduleStatus, schedulePending } =
    useSetWorkflowScheduleStatus(workspaceId)
  const { detachedCopies } = useManagedResources(workspaceId)
  const [query, setQuery] = useState("")
  const [kind, setKind] = useState<Kind | null>(null)
  const [status, setStatus] = useState<StatusFilter>("all")
  const [vendor, setVendor] = useState("all")
  const [collapsed, setCollapsed] = useState<Set<Kind>>(new Set())
  const [detachedOpen, setDetachedOpen] = useState(false)
  const [detachTarget, setDetachTarget] = useState<DetachTarget | null>(null)
  const counts = contentPackCounts(bundle)
  const collisions = bundle.install.collisions ?? []
  const hasManagedTarget = bundle.install.has_managed_target === true
  const installErrorDetail = installError
    ? (getApiErrorDetail(installError) ?? installError.message)
    : null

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
  const workflows = bundle.workflows.filter(
    (workflow) =>
      (!needle ||
        workflow.title.toLowerCase().includes(needle) ||
        workflow.alias.toLowerCase().includes(needle) ||
        (workflow.description ?? "").toLowerCase().includes(needle)) &&
      (status === "all" ||
        (status === "active") === (workflow.ready === true)) &&
      (vendor === "all" || (workflow.requires ?? []).includes(vendor))
  )
  const showSkills = kind === null || kind === "skills"
  const showAgents = kind === null || kind === "agents"
  const showWorkflows =
    bundle.workflows.length > 0 && (kind === null || kind === "workflows")
  const total =
    bundle.skills.length + bundle.agents.length + bundle.workflows.length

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
  const onDetach = canDetach
    ? (target: DetachTarget) => setDetachTarget(target)
    : undefined
  const onToggleSchedule = canUpdateSchedules
    ? (scheduleId: string, nextStatus: "online" | "offline") =>
        void setWorkflowScheduleStatus({ scheduleId, status: nextStatus })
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
        <Button
          size="sm"
          variant="outline"
          onClick={() => setDetachedOpen(true)}
        >
          <UnlinkIcon className="mr-1.5 size-3.5" />
          Detached copies
          {detachedCopies.length > 0 && (
            <span className="ml-1.5 rounded bg-muted px-1 text-[11px] text-muted-foreground">
              {detachedCopies.length}
            </span>
          )}
        </Button>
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
          {bundle.workflows.length > 0 && (
            <KindTab
              active={kind === "workflows"}
              label="Workflows"
              detail={`${counts.workflowsReady}/${bundle.workflows.length} ready`}
              onClick={() => setKind(kind === "workflows" ? null : "workflows")}
            />
          )}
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
      {ossSetupEnabled && !hasManagedTarget && collisions.length > 0 && (
        <ContentPackCollisionBanner
          workspaceId={workspaceId}
          collisions={collisions}
          canRetry={canInstallResources}
          retryPending={installPending}
          retryError={installError}
          onRetry={() => void installContentPack()}
        />
      )}
      {ossSetupEnabled &&
        !hasManagedTarget &&
        collisions.length === 0 &&
        !bundle.install.installed &&
        canInstallResources && (
          <div className="flex items-center gap-3 border-b bg-indigo-950/30 px-4 py-2.5">
            <p className="flex-1 text-xs">
              Built-in resources aren&apos;t installed in this workspace yet.
              {installErrorDetail && (
                <span className="block text-destructive">
                  {installErrorDetail}
                </span>
              )}
            </p>
            <Button
              size="sm"
              disabled={installPending}
              onClick={() => void installContentPack()}
            >
              {installPending ? "Installing..." : "Install built-in resources"}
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
                onDetach={onDetach}
              />
            ))}
          </Section>
        )}
        {showWorkflows && (
          <Section
            title="Workflows"
            detail={`${counts.workflowsReady}/${bundle.workflows.length} ready`}
            collapsed={collapsed.has("workflows")}
            onToggle={() => toggleSection("workflows")}
          >
            {workflows.map((workflow) => (
              <WorkflowRow
                key={workflow.alias}
                workspaceId={workspaceId}
                bundle={bundle}
                workflow={workflow}
                onConnect={onConnect}
                onDetach={onDetach}
                onToggleSchedule={onToggleSchedule}
                schedulePending={schedulePending}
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
                onDetach={onDetach}
              />
            ))}
          </Section>
        )}
        <p className="px-4 py-3 text-xs text-muted-foreground">
          Built-in resources come from the Tracecat content pack (v
          {bundle.install.installed_version ?? bundle.version}). Managed
          resources stay locked and receive upgrades automatically — detach a
          copy anytime to customize.
        </p>
      </div>
      <DetachedCopiesDialog
        open={detachedOpen}
        onOpenChange={setDetachedOpen}
        workspaceId={workspaceId}
        detachedCopies={detachedCopies}
      />
      {detachTarget && (
        <DetachDialog
          open
          onOpenChange={(open) => {
            if (!open) setDetachTarget(null)
          }}
          resourceType={detachTarget.resourceType}
          localId={detachTarget.localId}
          currentName={detachTarget.currentName}
        />
      )}
    </div>
  )
}

function detachedCopyHref(
  workspaceId: string,
  copy: DetachedCopyRead
): string | null {
  const base = `/workspaces/${workspaceId}`
  switch (copy.resource_type) {
    case "workflow":
      return `${base}/workflows/${copy.workflow_id ?? copy.local_id}`
    case "agent_preset":
      return `${base}/agents/${copy.local_id}`
    case "skill":
      return `${base}/skills/${copy.local_id}`
    case "table":
      return `${base}/tables/${copy.local_id}`
    default:
      return null
  }
}

function detachedCopyKindLabel(resourceType: SyncResourceType): string {
  switch (resourceType) {
    case "agent_preset":
      return "Agent"
    case "skill":
      return "Skill"
    case "table":
      return "Table"
    case "workflow":
      return "Workflow"
    default:
      return resourceType
  }
}

function DetachedCopyIcon({
  resourceType,
}: {
  resourceType: SyncResourceType
}) {
  switch (resourceType) {
    case "agent_preset":
      return (
        <MousePointerClickIcon className="size-3.5 text-muted-foreground" />
      )
    case "skill":
      return <DiamondIcon className="size-3.5 text-muted-foreground" />
    case "table":
      return <TableIcon className="size-3.5 text-muted-foreground" />
    case "workflow":
      return <WorkflowIcon className="size-3.5 text-muted-foreground" />
    default:
      return <UnlinkIcon className="size-3.5 text-muted-foreground" />
  }
}

function DetachedCopiesDialog({
  open,
  onOpenChange,
  workspaceId,
  detachedCopies,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspaceId: string
  detachedCopies: DetachedCopyRead[]
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Detached copies</DialogTitle>
          <DialogDescription>
            Editable copies created from managed built-in resources. They are
            owned by this workspace and won&apos;t be overwritten on upgrade.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          {detachedCopies.length === 0 ? (
            <p className="py-6 text-center text-xs text-muted-foreground">
              No detached copies yet. Use &ldquo;Detach a copy&rdquo; on any
              built-in resource to customize your own editable version.
            </p>
          ) : (
            <ul className="divide-y rounded-md border">
              {detachedCopies.map((copy) => {
                const href = detachedCopyHref(workspaceId, copy)
                const kindLabel = detachedCopyKindLabel(copy.resource_type)
                return (
                  <li
                    key={`${copy.resource_type}:${copy.local_id}`}
                    className="flex items-center gap-3 px-3 py-2.5 text-xs"
                  >
                    <DetachedCopyIcon resourceType={copy.resource_type} />
                    <div className="min-w-0 flex-1">
                      <p className="truncate font-medium text-foreground">
                        Detached from{" "}
                        <span className="font-mono">{copy.original_name}</span>
                      </p>
                      <p className="text-[11px] text-muted-foreground">
                        {kindLabel} · Detached{" "}
                        {new Date(copy.detached_at).toLocaleDateString()}
                      </p>
                    </div>
                    {href && (
                      <Button size="sm" variant="outline" asChild>
                        <Link href={href} onClick={() => onOpenChange(false)}>
                          Open
                          <ExternalLinkIcon className="ml-1.5 size-3" />
                        </Link>
                      </Button>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
        </DialogBody>
      </DialogContent>
    </Dialog>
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
