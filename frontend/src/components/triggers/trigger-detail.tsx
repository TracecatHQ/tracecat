"use client"

import {
  ChevronLeftIcon,
  MousePointerClickIcon,
  PlusIcon,
  Trash2Icon,
  TriangleAlertIcon,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useState } from "react"
import type { TriggerBindingRead, TriggerRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  ExtensionBannersSlot,
  findExtensionTargetType,
  findExtensionTriggerKind,
  getTriggerDetailViews,
} from "@/components/extensions/extension-slots"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AddTargetDialog } from "@/components/triggers/add-target-dialog"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import type { TriggerKindDefinition } from "@/components/triggers/trigger-kind-types"
import { getTriggerKind } from "@/components/triggers/trigger-kinds"
import {
  TriggerRunsPanel,
  TriggerStoppedEventsPanel,
} from "@/components/triggers/trigger-runs"
import { TriggerStatusLabel } from "@/components/triggers/trigger-status"
import {
  RUN_ACTION_BY_TARGET,
  useCanRunTarget,
  useHasScopes,
} from "@/components/triggers/trigger-target-scopes"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "@/components/ui/use-toast"
import { type EntitlementKey, useEntitlements } from "@/hooks/use-entitlements"
import { useTriggerStoppedEvents } from "@/hooks/use-trigger-runs"
import { useTrigger, useTriggerMutations } from "@/hooks/use-triggers"
import { getErrorStatus } from "@/lib/errors"
import { workflowUuidToShortId } from "@/lib/workflow-ids"
import { useWorkspaceId } from "@/providers/workspace-id"

/** One trigger: its status, targets and kind settings. */
export function TriggerDetail({ triggerId }: { triggerId: string }) {
  const workspaceId = useWorkspaceId()
  const { data: trigger, isLoading, error } = useTrigger(workspaceId, triggerId)

  if (isLoading) {
    return <CenteredSpinner />
  }

  let body: React.ReactNode
  if (error || !trigger) {
    body = (
      <p className="text-xs text-destructive">
        {getErrorStatus(error) === 404
          ? "This trigger doesn't exist or was deleted."
          : `Couldn't load the trigger. ${describeTriggerError(error)}`}
      </p>
    )
  } else {
    body = <TriggerDetailBody workspaceId={workspaceId} trigger={trigger} />
  }

  return (
    <div className="size-full overflow-auto">
      <div className="container flex h-full max-w-[1000px] flex-col space-y-12 py-8">
        <div className="space-y-4">
          <Link
            href={`/workspaces/${workspaceId}/triggers`}
            className="inline-flex items-center text-xs text-muted-foreground hover:text-foreground"
          >
            <ChevronLeftIcon className="mr-1 size-3.5" />
            Triggers
          </Link>
          {body}
        </div>
      </div>
    </div>
  )
}

function TriggerDetailBody({
  workspaceId,
  trigger,
}: {
  workspaceId: string
  trigger: TriggerRead
}) {
  const router = useRouter()
  const canUpdateTriggers = useScopeCheck("trigger:update")
  const canDeleteTriggers = useScopeCheck("trigger:delete")
  const hasScopes = useHasScopes()
  const { updateTrigger, deleteTrigger } = useTriggerMutations(workspaceId)
  const [addTargetOpen, setAddTargetOpen] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const isObjectStorage = trigger.kind === "object_storage"
  // Events wait in the outbox for object storage and for webhooks (with wait
  // mode off; stopped ones stay listed after it is turned back on).
  const hasOutbox = isObjectStorage || trigger.kind === "webhook"
  const extraViews = getTriggerDetailViews({ workspaceId, trigger })
  const extraViewIds = new Set(extraViews.map((view) => view.id))
  const tab = triggerTabFromParam(
    searchParams?.get("tab"),
    hasOutbox,
    extraViewIds
  )
  // A database read, done on load so the tab can show a count.
  const stoppedEvents = useTriggerStoppedEvents(workspaceId, trigger.id, {
    enabled: hasOutbox,
  })
  let stoppedCount: string | undefined
  if (!stoppedEvents.isLoading && !stoppedEvents.error) {
    stoppedCount = `${stoppedEvents.items.length}${stoppedEvents.hasNextPage ? "+" : ""}`
  }
  const definition = getTriggerKind(trigger)
  const extensionKind = definition
    ? undefined
    : findExtensionTriggerKind(trigger.kind)
  const { hasEntitlement } = useEntitlements()
  const fixedTargets = fixedTargetsOf(definition, trigger, hasEntitlement)
  // A trigger's own workflow is always one of its targets.
  const ownWorkflowId =
    "workflow_id" in trigger.config && trigger.config.workflow_id
      ? workflowUuidToShortId(trigger.config.workflow_id)
      : null
  // The kind may need its own scopes too, such as schedule:update. A trigger
  // with no workflow of its own changes no workflow.
  let kindUpdateScopes: readonly string[] = []
  let kindDeleteScopes: readonly string[] = []
  if (trigger.kind === "case_trigger" && ownWorkflowId === null) {
    kindUpdateScopes = definition?.targetsScopes?.update ?? []
    kindDeleteScopes = definition?.targetsScopes?.delete ?? []
  } else if (definition) {
    kindUpdateScopes = definition.scopes.update
    kindDeleteScopes = definition.scopes.delete
  } else if (extensionKind?.scopes) {
    kindUpdateScopes = extensionKind.scopes.update ?? []
    kindDeleteScopes = extensionKind.scopes.delete ?? []
  }
  const canUpdate =
    canUpdateTriggers === true && hasScopes(kindUpdateScopes) === true
  const canDelete =
    canDeleteTriggers === true && hasScopes(kindDeleteScopes) === true
  const Icon = definition?.icon ?? extensionKind?.icon ?? ZapIcon
  let settingsContent: React.ReactNode
  if (definition) {
    settingsContent = (
      <definition.Details workspaceId={workspaceId} trigger={trigger} />
    )
  } else if (extensionKind?.Details) {
    const ExtensionDetails = extensionKind.Details
    settingsContent = (
      <ExtensionDetails workspaceId={workspaceId} trigger={trigger} />
    )
  } else {
    settingsContent = (
      <p className="text-xs text-muted-foreground">
        This version of Tracecat can&apos;t show settings for {trigger.kind}{" "}
        triggers.
      </p>
    )
  }
  const canRunTarget = useCanRunTarget()
  // Putting the trigger online makes every online target live. The built-in
  // API enforces execute scopes for built-in targets; extension target
  // `executeScope` checks here mirror the extension backend's authorization.
  let onlineBlockedReason: string | undefined
  if (trigger.status === "offline") {
    for (const binding of trigger.bindings) {
      if (binding.status !== "online") {
        continue
      }
      if (
        binding.target_type === "workflow" ||
        binding.target_type === "agent"
      ) {
        if (canRunTarget(binding.target_type) !== true) {
          onlineBlockedReason = `You need permission to ${RUN_ACTION_BY_TARGET[binding.target_type]} to put this trigger online.`
          break
        }
      } else {
        const extTarget = findExtensionTargetType(binding.target_type)
        if (
          extTarget?.executeScope &&
          hasScopes([extTarget.executeScope]) !== true
        ) {
          onlineBlockedReason = `You need permission (${extTarget.executeScope}) to put this trigger online.`
          break
        }
      }
    }
  }

  function selectTab(next: string) {
    const params = new URLSearchParams(searchParams?.toString())
    if (next === "overview") {
      params.delete("tab")
    } else {
      params.set("tab", next)
    }
    const query = params.toString()
    router.replace(query ? `${pathname}?${query}` : (pathname ?? ""), {
      scroll: false,
    })
  }

  async function setOnline(online: boolean) {
    try {
      await updateTrigger.mutateAsync({
        triggerId: trigger.id,
        requestBody: { status: online ? "online" : "offline" },
      })
    } catch (error) {
      toast({
        title: online
          ? "Couldn't put the trigger online"
          : "Couldn't take the trigger offline",
        description: describeTriggerError(error),
        variant: "destructive",
      })
    }
  }

  async function handleDelete() {
    try {
      await deleteTrigger.mutateAsync(trigger.id)
      toast({ title: "Trigger deleted" })
      router.push(`/workspaces/${workspaceId}/triggers`)
    } catch (error) {
      toast({
        title: "Couldn't delete the trigger",
        description: describeTriggerError(error),
        variant: "destructive",
      })
    } finally {
      setConfirmDelete(false)
    }
  }

  return (
    <div className="space-y-12">
      <ExtensionBannersSlot
        placement="trigger-detail"
        context={{ workspaceId, trigger }}
      />
      <div className="flex w-full items-start justify-between gap-4">
        <div className="items-start space-y-3 text-left">
          <h2 className="flex items-center gap-2 text-2xl font-semibold tracking-tight">
            <Icon className="size-5 text-muted-foreground" />
            {trigger.name}
          </h2>
          <p className="text-base text-muted-foreground">
            {definition?.label ?? extensionKind?.label ?? trigger.kind} trigger
          </p>
        </div>
        <div className="flex items-center gap-3">
          <TriggerStatusLabel status={trigger.status} />
          <span title={onlineBlockedReason}>
            <Switch
              aria-label={`${trigger.name} online`}
              checked={trigger.status === "online"}
              disabled={
                canUpdate !== true ||
                updateTrigger.isPending ||
                onlineBlockedReason !== undefined
              }
              onCheckedChange={setOnline}
            />
          </span>
          {canDelete === true ? (
            <Button
              variant="ghost"
              size="icon"
              className="size-7 text-destructive"
              aria-label={`Delete ${trigger.name}`}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2Icon className="size-4" />
            </Button>
          ) : null}
        </div>
      </div>

      <Tabs value={tab} onValueChange={selectTab} className="space-y-8">
        <TabsList className="flex h-auto w-full justify-start gap-5 overflow-x-auto overflow-y-hidden rounded-none border-b bg-transparent p-0">
          <TriggerTab value="overview" label="Overview" />
          <TriggerTab value="runs" label="Runs" />
          {hasOutbox ? (
            <TriggerTab
              value="stopped-events"
              label="Stopped events"
              count={stoppedCount}
            />
          ) : null}
          {extraViews.map((view) => (
            <TriggerTab key={view.id} value={view.id} label={view.label} />
          ))}
        </TabsList>
        {/* Kept mounted while hidden, so an unsaved bucket pin and the
            setup steps' open state survive a visit to another tab. */}
        <TabsContent forceMount value="overview" className="mt-0 space-y-12">
          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <div>
                <h3 className="text-sm font-semibold">Targets</h3>
                <p className="text-xs text-muted-foreground">
                  Workflows and agents this trigger starts. Each runs only while
                  it and the trigger are online.
                </p>
              </div>
              {canUpdate === true &&
              !fixedTargets &&
              (!definition?.targetsEntitlement ||
                hasEntitlement(definition.targetsEntitlement)) ? (
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7"
                  onClick={() => setAddTargetOpen(true)}
                >
                  <PlusIcon className="mr-1 size-3.5" />
                  Add target
                </Button>
              ) : null}
            </div>
            {trigger.bindings.length === 0 ? (
              <p className="rounded-md border border-dashed px-4 py-6 text-center text-xs text-muted-foreground">
                No targets yet. Add a workflow or an agent to run on each event.
              </p>
            ) : (
              <div className="divide-y rounded-md border">
                {trigger.bindings.map((binding) => (
                  <TargetRow
                    key={binding.id}
                    workspaceId={workspaceId}
                    trigger={trigger}
                    binding={binding}
                    fixed={
                      // The own workflow's target never changes. A kind that
                      // can take more targets keeps the others removable even
                      // without its plan feature (removing never needs it).
                      (Boolean(fixedTargets) &&
                        !definition?.targetsEntitlement) ||
                      (binding.target_type === "workflow" &&
                        workflowUuidToShortId(binding.target_id) ===
                          ownWorkflowId)
                    }
                  />
                ))}
              </div>
            )}
            {fixedTargets ? (
              <p className="text-xs text-muted-foreground">{fixedTargets}</p>
            ) : null}
          </section>

          <section className="space-y-3">
            <h3 className="text-sm font-semibold">Settings</h3>
            {settingsContent}
          </section>
        </TabsContent>
        {/* Mounted only while open, so its Temporal query waits for the tab. */}
        <TabsContent value="runs" className="mt-0">
          <TriggerRunsPanel workspaceId={workspaceId} trigger={trigger} />
        </TabsContent>
        {hasOutbox ? (
          <TabsContent value="stopped-events" className="mt-0">
            <TriggerStoppedEventsPanel
              events={stoppedEvents}
              kind={trigger.kind === "webhook" ? "webhook" : "object_storage"}
            />
          </TabsContent>
        ) : null}
        {extraViews.map((view) => (
          <TabsContent key={view.id} value={view.id} className="mt-0">
            <view.Component workspaceId={workspaceId} trigger={trigger} />
          </TabsContent>
        ))}
      </Tabs>

      {addTargetOpen ? (
        <AddTargetDialog
          workspaceId={workspaceId}
          trigger={trigger}
          open={addTargetOpen}
          onOpenChange={setAddTargetOpen}
        />
      ) : null}

      <AlertDialog open={confirmDelete} onOpenChange={setConfirmDelete}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {trigger.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              {definition?.deleteDescription ??
                extensionKind?.deleteDescription ??
                "Its targets are removed too."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={deleteTrigger.isPending}
              onClick={handleDelete}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

/** The trigger page's tabs, picked by its `tab` search param. */
type TriggerTab = "overview" | "runs" | "stopped-events" | (string & {})

/** The tab a `tab` search param names; anything else opens Overview. */
/**
 * Why a trigger's targets can't change right now, or `undefined` when they
 * can: the kind's own rule if it has one (`fixedTargetsFor`), else its fixed
 * message unless the plan feature for more targets is on.
 */
function fixedTargetsOf(
  definition: TriggerKindDefinition | undefined,
  trigger: TriggerRead,
  hasEntitlement: (key: EntitlementKey) => boolean
): string | undefined {
  if (definition?.fixedTargetsFor) {
    return definition.fixedTargetsFor(
      trigger,
      hasEntitlement(definition.targetsEntitlement ?? "trigger_targets")
    )
  }
  if (
    definition?.targetsEntitlement &&
    hasEntitlement(definition.targetsEntitlement)
  ) {
    return undefined
  }
  return definition?.fixedTargets
}

function triggerTabFromParam(
  tab: string | null | undefined,
  hasOutbox: boolean,
  extraViewIds: ReadonlySet<string>
): TriggerTab {
  if (tab === "runs") {
    return "runs"
  }
  if (tab === "stopped-events" && hasOutbox) {
    return "stopped-events"
  }
  if (tab && extraViewIds.has(tab)) {
    return tab
  }
  return "overview"
}

function TriggerTab({
  value,
  label,
  count,
}: {
  value: TriggerTab
  label: string
  count?: string
}) {
  return (
    <TabsTrigger
      value={value}
      disableUnderline
      className="h-9 gap-1.5 rounded-none border-b-2 border-transparent px-0 text-xs data-[state=active]:border-foreground data-[state=active]:bg-transparent data-[state=active]:text-foreground"
    >
      {label}
      {count !== undefined ? (
        <span className="text-[11px] font-normal text-muted-foreground">
          {count}
        </span>
      ) : null}
    </TabsTrigger>
  )
}

function targetHref(
  workspaceId: string,
  binding: TriggerBindingRead
): string | undefined {
  if (binding.target_type === "agent") {
    return `/workspaces/${workspaceId}/agents/${binding.target_id}`
  }
  if (binding.target_type === "workflow") {
    return `/workspaces/${workspaceId}/workflows/${workflowUuidToShortId(binding.target_id)}`
  }
  return findExtensionTargetType(binding.target_type)?.getHref?.(
    workspaceId,
    binding
  )
}

function TargetRow({
  workspaceId,
  trigger,
  binding,
  fixed,
}: {
  workspaceId: string
  trigger: TriggerRead
  binding: TriggerBindingRead
  /** This target can't change: no switch or remove. */
  fixed: boolean
}) {
  const canUpdate = useScopeCheck("trigger:update")
  const canDelete = useScopeCheck("trigger:delete")
  const hasScopes = useHasScopes()
  const { updateBinding, deleteBinding } = useTriggerMutations(workspaceId)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const canRunTarget = useCanRunTarget()
  const isAgent = binding.target_type === "agent"
  const isWorkflow = binding.target_type === "workflow"
  const isBuiltinTarget = isAgent || isWorkflow
  const extensionTarget = isBuiltinTarget
    ? undefined
    : findExtensionTargetType(binding.target_type)
  let onlineBlockedReason: string | undefined
  if (binding.status === "offline") {
    if (isBuiltinTarget && canRunTarget(binding.target_type) !== true) {
      onlineBlockedReason = `You need permission to ${RUN_ACTION_BY_TARGET[binding.target_type]} to put this target online.`
    } else if (
      extensionTarget?.executeScope &&
      hasScopes([extensionTarget.executeScope]) !== true
    ) {
      onlineBlockedReason = `You need permission (${extensionTarget.executeScope}) to put this target online.`
    }
  }
  let Icon = WorkflowIcon
  let targetLabel = "Workflow"
  if (isAgent) {
    Icon = MousePointerClickIcon
    targetLabel = "Agent"
  } else if (!isWorkflow) {
    Icon = extensionTarget?.icon ?? WorkflowIcon
    targetLabel = extensionTarget?.label ?? binding.target_type
  }
  const href = targetHref(workspaceId, binding)
  const cannotStart = binding.health === "cannot_start"
  const healthReason = binding.health_reason ?? "This target can't start."

  async function setOnline(online: boolean) {
    try {
      const updated = await updateBinding.mutateAsync({
        triggerId: trigger.id,
        bindingId: binding.id,
        requestBody: { status: online ? "online" : "offline" },
      })
      if (online && updated?.health === "cannot_start") {
        toast({
          title: "Target is online, but can't start",
          description: updated.health_reason ?? "This target can't start.",
        })
      }
    } catch (error) {
      toast({
        title: online
          ? "Couldn't put the target online"
          : "Couldn't take the target offline",
        description: describeTriggerError(error),
        variant: "destructive",
      })
    }
  }

  async function handleRemove() {
    try {
      await deleteBinding.mutateAsync({
        triggerId: trigger.id,
        bindingId: binding.id,
      })
      toast({ title: "Target removed" })
    } catch (error) {
      toast({
        title: "Couldn't remove the target",
        description: describeTriggerError(error),
        variant: "destructive",
      })
    } finally {
      setConfirmRemove(false)
    }
  }

  return (
    <div className="flex items-center gap-3 px-4 py-2.5">
      <Icon className="size-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        {href ? (
          <Link
            href={href}
            className="block truncate text-xs font-medium hover:underline"
          >
            {binding.target_name}
          </Link>
        ) : (
          <span className="block truncate text-xs font-medium">
            {binding.target_name}
          </span>
        )}
        {isAgent && binding.instruction ? (
          <p
            className="truncate text-xs text-muted-foreground"
            title={binding.instruction}
          >
            {binding.instruction}
          </p>
        ) : null}
        {cannotStart ? (
          <p
            role="status"
            className="mt-1 flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-500"
          >
            <TriangleAlertIcon
              className="size-3.5 shrink-0"
              aria-hidden="true"
            />
            <span>{healthReason}</span>
          </p>
        ) : null}
      </div>
      {/* The icon says the same; narrow screens give the name the room. */}
      <span className="hidden w-14 shrink-0 text-xs text-muted-foreground sm:inline">
        {targetLabel}
      </span>
      <span className="w-16 shrink-0">
        <TriggerStatusLabel status={binding.status} />
      </span>
      {fixed ? null : (
        <TargetControls
          binding={binding}
          canUpdate={canUpdate}
          canDelete={canDelete}
          pending={updateBinding.isPending}
          onlineBlockedReason={onlineBlockedReason}
          onToggle={setOnline}
          onRemove={() => setConfirmRemove(true)}
        />
      )}
      <AlertDialog open={confirmRemove} onOpenChange={setConfirmRemove}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove {binding.target_name}?</AlertDialogTitle>
            <AlertDialogDescription>
              {trigger.name} stops starting this {targetLabel.toLowerCase()}.
              You can add it again later.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={deleteBinding.isPending}
              onClick={handleRemove}
            >
              Remove
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

/** A target's online switch and remove button. */
function TargetControls({
  binding,
  canUpdate,
  canDelete,
  pending,
  onlineBlockedReason,
  onToggle,
  onRemove,
}: {
  binding: TriggerBindingRead
  canUpdate: boolean | undefined
  canDelete: boolean | undefined
  pending: boolean
  onlineBlockedReason: string | undefined
  onToggle: (online: boolean) => void
  onRemove: () => void
}) {
  return (
    <>
      <span title={onlineBlockedReason}>
        <Switch
          aria-label={`${binding.target_name} online`}
          checked={binding.status === "online"}
          disabled={
            canUpdate !== true || pending || onlineBlockedReason !== undefined
          }
          onCheckedChange={onToggle}
        />
      </span>
      {canDelete === true ? (
        <Button
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label={`Remove ${binding.target_name}`}
          onClick={onRemove}
        >
          <Trash2Icon className="size-4" />
        </Button>
      ) : null}
    </>
  )
}
