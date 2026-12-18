"use client"

import { PencilIcon } from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type { TriggerRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { WebhookSettingsDialog } from "@/components/builder/panel/trigger-panel"
import { CopyableValue } from "@/components/triggers/object-storage/copyable-value"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import type { TriggerKindDetailsProps } from "@/components/triggers/trigger-kind-types"
import { useHasScopes } from "@/components/triggers/trigger-target-scopes"
import { Button } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { useTriggerMutations } from "@/hooks/use-triggers"
import { useWebhook } from "@/lib/hooks"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

/**
 * Why a webhook trigger's targets can't change right now, or `undefined`
 * when they can. Without `trigger_targets` a webhook runs its own workflow
 * only; with it, wait mode on still holds it to that one workflow. A webhook
 * left with wait mode off after the plan lapsed keeps its targets editable,
 * so the extra ones can be removed and wait mode turned back on.
 */
export function webhookFixedTargets(
  trigger: TriggerRead,
  hasTriggerTargets: boolean
): string | undefined {
  const awaitable =
    trigger.config.kind !== "webhook" || trigger.config.awaitable
  if (!hasTriggerTargets && awaitable) {
    return "A webhook runs the workflow it belongs to. To run another workflow, use that workflow's webhook."
  }
  if (awaitable) {
    return "Wait mode is on, so this webhook runs the workflow it belongs to only. Turn wait mode off below to add workflows and agents."
  }
  return undefined
}

/** "POST" or "GET, POST · 2 allowed IPs", for the list's source column. */
export function describeWebhook(trigger: TriggerRead): string {
  if (trigger.config.kind !== "webhook") {
    return ""
  }
  const methods = [...trigger.config.methods].sort().join(", ")
  const allowed = trigger.config.allowlisted_cidrs.length
  if (allowed === 0) {
    return methods
  }
  return `${methods} · ${allowed} allowed ${allowed === 1 ? "IP range" : "IP ranges"}`
}

function apiKeyState(trigger: TriggerRead): string {
  if (trigger.config.kind !== "webhook" || !trigger.config.api_key) {
    return "None"
  }
  const { api_key: key } = trigger.config
  return key.is_active
    ? `Active (${key.preview})`
    : `Revoked (${key.preview}): requests are refused`
}

/**
 * The settings of a webhook trigger: its workflow, URL and request rules.
 * Changes go through the workflow's Webhook panel, which edits the same row.
 */
export function WebhookTriggerDetails({
  workspaceId,
  trigger,
}: TriggerKindDetailsProps) {
  const hasScopes = useHasScopes()
  const [editOpen, setEditOpen] = useState(false)
  const { isManaged } = useManagedResources(workspaceId)
  const workflowId =
    trigger.config.kind === "webhook" ? trigger.config.workflow_id : ""
  // The dialog edits the workflow's webhook row, fetched once it opens.
  const { data: webhook } = useWebhook(workspaceId, workflowId, {
    enabled: editOpen,
  })
  if (trigger.config.kind !== "webhook") {
    return null
  }
  const config = trigger.config
  const canEdit = hasScopes(["workflow:update"]) === true
  // A managed workflow's webhook settings come from its package; only the
  // on/off switch stays editable, as in the workflow's Webhook panel.
  const readOnly = isManaged("workflow", config.workflow_id)
  const ownWorkflow = workflowUuidToShortId(config.workflow_id)
  const binding = trigger.bindings.find(
    (each) => workflowUuidToShortId(each.target_id) === ownWorkflow
  )
  const muted = <span className="text-muted-foreground">None</span>
  const workflowHref = `/workspaces/${workspaceId}/workflows/${workflowUuidToShortId(config.workflow_id)}`
  return (
    <div className="space-y-4">
      <div className="space-y-2">
        <p className="text-xs text-muted-foreground">URL</p>
        <CopyableValue value={config.url} toastMessage="Copied URL" />
        <p className="text-xs text-muted-foreground">
          The URL contains the webhook&apos;s secret. Share it only with the
          sender.
        </p>
      </div>
      <dl className="grid grid-cols-[120px_1fr] gap-x-4 gap-y-2 text-xs">
        <dt className="text-muted-foreground">Workflow</dt>
        <dd>
          <Link href={workflowHref} className="hover:underline">
            {binding?.target_name ?? config.workflow_id}
          </Link>
        </dd>
        <dt className="text-muted-foreground">Methods</dt>
        <dd>{[...config.methods].sort().join(", ") || muted}</dd>
        <dt className="text-muted-foreground">IP allowlist</dt>
        <dd className="font-mono">
          {config.allowlisted_cidrs.length
            ? config.allowlisted_cidrs.join(", ")
            : muted}
        </dd>
        <dt className="text-muted-foreground">Request headers</dt>
        <dd>{config.include_headers ? "Included" : "Body only"}</dd>
        <dt className="text-muted-foreground">API key</dt>
        <dd>{apiKeyState(trigger)}</dd>
        <dt className="text-muted-foreground">Webhook ID</dt>
        <dd className="font-mono">{config.webhook_id}</dd>
      </dl>
      <WebhookWaitMode workspaceId={workspaceId} trigger={trigger} />
      {canEdit ? (
        <Button
          variant="outline"
          size="sm"
          className="h-7"
          onClick={() => setEditOpen(true)}
        >
          <PencilIcon className="mr-1 size-3.5" />
          {readOnly ? "View settings" : "Edit settings"}
        </Button>
      ) : null}
      {webhook ? (
        <WebhookSettingsDialog
          open={editOpen}
          onOpenChange={setEditOpen}
          workflowTitle={binding?.target_name ?? trigger.name}
          workflowId={config.workflow_id}
          webhook={webhook}
          readOnly={readOnly}
        />
      ) : null}
      <p className="text-xs text-muted-foreground">
        This is the workflow&apos;s webhook: changes here and on the
        workflow&apos;s Webhook panel are the same change.
      </p>
    </div>
  )
}

/**
 * The wait mode switch. On: the webhook runs its own workflow only, and its
 * `/wait` and `/draft` URLs work. Off: it starts every target. Shown only
 * with `trigger_targets`, or when wait mode is already off.
 */
function WebhookWaitMode({ workspaceId, trigger }: TriggerKindDetailsProps) {
  const { hasEntitlement } = useEntitlements()
  const canUpdateTriggers = useScopeCheck("trigger:update")
  const hasScopes = useHasScopes()
  const { updateTrigger } = useTriggerMutations(workspaceId)
  if (trigger.config.kind !== "webhook") {
    return null
  }
  const config = trigger.config
  const entitled = hasEntitlement("trigger_targets")
  if (!entitled && config.awaitable) {
    return null
  }
  const ownWorkflow = workflowUuidToShortId(config.workflow_id)
  const others = trigger.bindings.filter(
    (each) => workflowUuidToShortId(each.target_id) !== ownWorkflow
  ).length
  let blockedReason: string | undefined
  if (canUpdateTriggers !== true || hasScopes(["workflow:update"]) !== true) {
    blockedReason = "You need permission to update this webhook."
  } else if (config.awaitable && !entitled) {
    blockedReason = "Your plan doesn't include starting several targets."
  } else if (!config.awaitable && others > 0) {
    blockedReason =
      "Remove the other targets first: wait mode runs one workflow."
  }

  async function setAwaitable(awaitable: boolean) {
    try {
      await updateTrigger.mutateAsync({
        triggerId: trigger.id,
        requestBody: {
          config: {
            kind: "webhook",
            workflow_id: config.workflow_id,
            awaitable,
          },
        },
      })
    } catch (error) {
      toast({
        title: awaitable
          ? "Couldn't turn wait mode on"
          : "Couldn't turn wait mode off",
        description: describeTriggerError(error),
        variant: "destructive",
      })
    }
  }

  return (
    <div className="flex items-start justify-between gap-4 rounded-md border px-4 py-3">
      <div className="space-y-1">
        <p className="text-xs font-medium">Wait mode</p>
        <p className="text-xs text-muted-foreground">
          {config.awaitable
            ? "On: each request runs this workflow only, and the /wait and /draft URLs work."
            : "Off: each request starts every online target. The /wait and /draft URLs answer 409."}
        </p>
      </div>
      <span title={blockedReason}>
        <Switch
          aria-label="Wait mode"
          checked={config.awaitable}
          disabled={updateTrigger.isPending || blockedReason !== undefined}
          onCheckedChange={setAwaitable}
        />
      </span>
    </div>
  )
}
