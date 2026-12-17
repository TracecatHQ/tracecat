"use client"

import {
  BlocksIcon,
  CircleDashedIcon,
  ExternalLinkIcon,
  MousePointerClickIcon,
  PlugIcon,
  PyramidIcon,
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
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { DetachDialog } from "@/components/managed/detach-dialog"
import { AlertNotification } from "@/components/notifications"
import {
  AgentRow,
  type DetachTarget,
  ResourceTableHeader,
  SkillRow,
  WorkflowRow,
} from "@/components/onboarding/builtin-resource-rows"
import { useSetupTracecat } from "@/components/onboarding/setup-tracecat-dialog"
import {
  contentPackCounts,
  pluralize,
} from "@/components/onboarding/setup-tracecat-model"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import {
  useContentPack,
  useInstallContentPack,
  useSetWorkflowScheduleStatus,
} from "@/hooks/use-content-pack"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { getApiErrorDetail } from "@/lib/errors"
import { cn } from "@/lib/utils"

type Kind = "skills" | "agents" | "workflows"
type StatusValue = "active" | "inactive"

const STATUS_OPTIONS: ReadonlyArray<{ value: StatusValue; label: string }> = [
  { value: "active", label: "Active or ready" },
  { value: "inactive", label: "Inactive or not ready" },
]

function isStatusValue(value: string): value is StatusValue {
  return value === "active" || value === "inactive"
}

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
  const ossSetupEnabled = useBuiltinContentPackEnabled()
  const canCreateAgents = useScopeCheck("agent:create")
  const canUpdateAgents = useScopeCheck("agent:update")
  const canCreateTables = useScopeCheck("table:create")
  const canUpdateTables = useScopeCheck("table:update")
  const canCreateWorkflows = useScopeCheck("workflow:create")
  const canUpdateWorkflows = useScopeCheck("workflow:update") === true
  const canCreateSchedules = useScopeCheck("schedule:create")
  const canUpdateSchedules = useScopeCheck("schedule:update") === true
  const canCreateSecrets = useScopeCheck("secret:create")
  const canUpdateSecrets = useScopeCheck("secret:update")
  const canCreateVariables = useScopeCheck("variable:create")
  const canUpdateVariables = useScopeCheck("variable:update")
  const canDetachWorkspace = useScopeCheck("workspace:update") === true
  const canDetachAgentResources =
    canDetachWorkspace && canCreateAgents === true && canUpdateAgents === true
  const canDetachWorkflows =
    canDetachWorkspace && canCreateWorkflows === true && canUpdateWorkflows
  const canInstallResources =
    canCreateAgents === true &&
    canUpdateAgents === true &&
    canCreateTables === true &&
    canUpdateTables === true &&
    canCreateWorkflows === true &&
    canUpdateWorkflows &&
    canCreateSchedules === true &&
    canUpdateSchedules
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
  const { detachedCopies, isManaged } = useManagedResources(workspaceId)
  const hasWebhookReadScope = useScopeCheck("workflow:read") === true
  const canReadWebhook = ossSetupEnabled && hasWebhookReadScope
  const [query, setQuery] = useState("")
  const [kind, setKind] = useState<Kind | null>(null)
  const [status, setStatus] = useState<MultiFilterState<StatusValue>>(
    createEmptyMultiFilter
  )
  const [vendor, setVendor] = useState<MultiFilterState<string>>(
    createEmptyMultiFilter
  )
  const [detachedOpen, setDetachedOpen] = useState(false)
  const [detachTarget, setDetachTarget] = useState<DetachTarget | null>(null)
  const counts = contentPackCounts(bundle)
  const hasManagedTarget = bundle.install.has_managed_target === true
  const installErrorDetail = installError
    ? (getApiErrorDetail(installError) ?? installError.message)
    : null

  const vendorOptions = bundle.connections.map((connection) => ({
    value: connection.id,
    label: connection.name,
  }))
  const connectionIdByName = new Map(
    bundle.connections.map((connection) => [connection.name, connection.id])
  )

  const needle = query.trim().toLowerCase()
  const skills = bundle.skills.filter(
    (skill) =>
      (!needle ||
        skill.slug.includes(needle) ||
        skill.title?.toLowerCase().includes(needle) ||
        skill.description.toLowerCase().includes(needle)) &&
      matchesMultiFilter<StatusValue>(
        skill.active ? "active" : "inactive",
        status
      ) &&
      matchesMultiFilter(skill.connection, vendor)
  )
  const agents = bundle.agents.filter((agent) => {
    const vendorIds = agent.slots
      .flatMap((slot) => slot.connections)
      .map((name) => connectionIdByName.get(name))
      .filter((id): id is string => id !== undefined)
    return (
      (!needle ||
        agent.name.toLowerCase().includes(needle) ||
        agent.description.toLowerCase().includes(needle)) &&
      matchesMultiFilter<StatusValue>(
        agent.ready ? "active" : "inactive",
        status
      ) &&
      matchesMultiFilter(vendorIds, vendor)
    )
  })
  const workflows = bundle.workflows.filter(
    (workflow) =>
      (!needle ||
        workflow.title.toLowerCase().includes(needle) ||
        workflow.alias.toLowerCase().includes(needle) ||
        (workflow.description ?? "").toLowerCase().includes(needle)) &&
      matchesMultiFilter<StatusValue>(
        workflow.ready === true ? "active" : "inactive",
        status
      ) &&
      matchesMultiFilter(workflow.requires ?? [], vendor)
  )
  const showSkills = kind === null || kind === "skills"
  const showAgents = kind === null || kind === "agents"
  const showWorkflows =
    bundle.workflows.length > 0 && (kind === null || kind === "workflows")
  const total =
    bundle.skills.length + bundle.agents.length + bundle.workflows.length

  const onConnect = canConnectTools
    ? (connectionId: string) => setup.open("tools", connectionId)
    : undefined
  const onDetachAgent =
    canDetachAgentResources && ossSetupEnabled
      ? (target: DetachTarget) => setDetachTarget(target)
      : undefined
  const onDetachWorkflow =
    canDetachWorkflows && ossSetupEnabled
      ? (target: DetachTarget) => setDetachTarget(target)
      : undefined
  const onToggleSchedule =
    ossSetupEnabled && canUpdateSchedules
      ? (scheduleId: string, nextStatus: "online" | "offline") => {
          void Promise.resolve(
            setWorkflowScheduleStatus({ scheduleId, status: nextStatus })
          ).catch(() => undefined)
        }
      : undefined

  const hasFilters =
    query.trim().length > 0 ||
    kind !== null ||
    isMultiFilterActive(status) ||
    isMultiFilterActive(vendor)

  return (
    <div className="flex size-full flex-col overflow-hidden">
      <PageToolbar
        actions={
          <>
            <span className="whitespace-nowrap text-xs text-muted-foreground">
              {pluralize(total, "resource")} · built in
            </span>
            {ossSetupEnabled && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 bg-background text-xs"
                onClick={() => setDetachedOpen(true)}
              >
                <UnlinkIcon className="mr-1 size-3.5" />
                Detached copies
                {detachedCopies.length > 0 && (
                  <span className="ml-1.5 rounded bg-muted px-1 text-[11px] text-muted-foreground">
                    {detachedCopies.length}
                  </span>
                )}
              </Button>
            )}
            {canConnectTools && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 bg-background text-xs"
                onClick={() => setup.open("tools")}
              >
                <PlugIcon className="mr-1 size-3.5" />
                Connect tools
              </Button>
            )}
          </>
        }
      >
        <ListHeaderSearch
          aria-label="Search library"
          placeholder="Search library..."
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          hasFilters ? (
            <FilterResetButton
              onReset={() => {
                setQuery("")
                setKind(null)
                setStatus(createEmptyMultiFilter())
                setVendor(createEmptyMultiFilter())
              }}
            />
          ) : undefined
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Library filters</legend>
          <div className="flex h-6 items-stretch rounded-md border border-input text-xs font-medium">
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
                onClick={() =>
                  setKind(kind === "workflows" ? null : "workflows")
                }
              />
            )}
          </div>
          {isMultiFilterActive(status) ? (
            <CaseMultiFilterChip
              label="Status"
              noun="status"
              icon={
                <CircleDashedIcon className="size-3.5 text-muted-foreground" />
              }
              options={[...STATUS_OPTIONS]}
              value={status.values}
              onChange={(values) =>
                setStatus((prev) => ({
                  ...prev,
                  values: values.filter(isStatusValue),
                }))
              }
              mode={status.mode}
              onModeChange={(mode) => setStatus((prev) => ({ ...prev, mode }))}
            />
          ) : null}
          {isMultiFilterActive(vendor) ? (
            <CaseMultiFilterChip
              label="Integration"
              noun="integration"
              icon={<BlocksIcon className="size-3.5 text-muted-foreground" />}
              options={vendorOptions}
              value={vendor.values}
              onChange={(values) => setVendor((prev) => ({ ...prev, values }))}
              mode={vendor.mode}
              onModeChange={(mode) => setVendor((prev) => ({ ...prev, mode }))}
            />
          ) : null}
          <CaseAddFilterMenu
            properties={
              [
                {
                  kind: "multi",
                  key: "status",
                  label: "Status",
                  icon: (
                    <CircleDashedIcon className="size-3.5 text-muted-foreground" />
                  ),
                  options: [...STATUS_OPTIONS],
                  value: status.values,
                  onChange: (values) =>
                    setStatus((prev) => ({
                      ...prev,
                      values: values.filter(isStatusValue),
                    })),
                },
                {
                  kind: "multi",
                  key: "vendor",
                  label: "Integration",
                  icon: (
                    <BlocksIcon className="size-3.5 text-muted-foreground" />
                  ),
                  options: vendorOptions,
                  value: vendor.values,
                  onChange: (values) =>
                    setVendor((prev) => ({ ...prev, values })),
                },
              ] satisfies CaseFilterProperty[]
            }
            showLabel={
              !isMultiFilterActive(status) && !isMultiFilterActive(vendor)
            }
          />
        </fieldset>
      </PageFilterBar>
      {ossSetupEnabled &&
        !hasManagedTarget &&
        !bundle.install.installed &&
        canInstallResources && (
          <div className="flex items-center gap-3 border-b py-2 pl-3 pr-4">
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
              className="h-7 text-xs"
              disabled={installPending}
              onClick={() => void installContentPack()}
            >
              {installPending ? "Installing..." : "Install built-in resources"}
            </Button>
          </div>
        )}
      <div role="table" className="flex-1 overflow-y-auto">
        <ResourceTableHeader />
        {showAgents &&
          agents.map((agent) => (
            <AgentRow
              key={agent.slug}
              workspaceId={workspaceId}
              bundle={bundle}
              agent={agent}
              onConnect={onConnect}
              onDetach={onDetachAgent}
            />
          ))}
        {showWorkflows &&
          workflows.map((workflow) => (
            <WorkflowRow
              key={workflow.alias}
              workspaceId={workspaceId}
              bundle={bundle}
              workflow={workflow}
              onConnect={onConnect}
              onDetach={onDetachWorkflow}
              onToggleSchedule={onToggleSchedule}
              schedulePending={schedulePending}
              canReadWebhook={canReadWebhook}
              readOnly={
                !canUpdateWorkflows ||
                isManaged(
                  "workflow",
                  bundle.install.workflow_ids?.[workflow.alias]
                )
              }
            />
          ))}
        {showSkills &&
          skills.map((skill) => (
            <SkillRow
              key={skill.slug}
              workspaceId={workspaceId}
              bundle={bundle}
              skill={skill}
              onConnect={onConnect}
              onDetach={onDetachAgent}
            />
          ))}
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
      return <PyramidIcon className="size-3.5 text-muted-foreground" />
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
        "flex items-center gap-1 px-2 first:rounded-l-md last:rounded-r-md",
        active ? "bg-muted text-foreground" : "text-muted-foreground"
      )}
    >
      {label}
      <span className="font-normal text-muted-foreground">{detail}</span>
    </button>
  )
}
