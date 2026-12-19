"use client"

import { PencilIcon } from "lucide-react"
import Link from "next/link"
import { type FormEvent, useState } from "react"
import type { CaseEventType, TriggerRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CASE_EVENT_SUGGESTIONS } from "@/components/builder/panel/case-event-suggestions"
import {
  CaseEventsField,
  CaseTagFiltersField,
} from "@/components/case-triggers/case-trigger-form-fields"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import { TriggerFormError } from "@/components/triggers/trigger-form-fields"
import type { TriggerKindDetailsProps } from "@/components/triggers/trigger-kind-types"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { toast } from "@/components/ui/use-toast"
import { useTriggerMutations } from "@/hooks/use-triggers"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

const EVENT_LABELS = new Map(
  CASE_EVENT_SUGGESTIONS.map((suggestion) => [
    suggestion.value,
    suggestion.label,
  ])
)

function eventLabel(eventType: string): string {
  return EVENT_LABELS.get(eventType) ?? eventType
}

/** "Case closed, Case created · 1 tag", for the list's source column. */
export function describeCaseTrigger(trigger: TriggerRead): string {
  if (trigger.config.kind !== "case_trigger") {
    return ""
  }
  const events = trigger.config.event_types.map(eventLabel).join(", ")
  const label = events || "No case events"
  const tags = trigger.config.tag_filters.length
  if (tags === 0) {
    return label
  }
  return `${label} · ${tags} ${tags === 1 ? "tag" : "tags"}`
}

/**
 * The settings of a case trigger trigger: its workflow, case events and tag
 * allowlist. The workflow page's Case triggers panel edits the same row. A
 * case trigger with no workflow of its own is edited here instead.
 */
export function CaseTriggerTriggerDetails({
  workspaceId,
  trigger,
}: TriggerKindDetailsProps) {
  if (trigger.config.kind !== "case_trigger") {
    return null
  }
  const config = trigger.config
  if (config.workflow_id === null) {
    return (
      <StandaloneCaseTriggerSettings
        workspaceId={workspaceId}
        trigger={trigger}
      />
    )
  }
  const ownWorkflowId = workflowUuidToShortId(config.workflow_id)
  const binding = trigger.bindings.find(
    (b) =>
      b.target_type === "workflow" &&
      workflowUuidToShortId(b.target_id) === ownWorkflowId
  )
  const muted = <span className="text-muted-foreground">None</span>
  const workflowHref = `/workspaces/${workspaceId}/workflows/${ownWorkflowId}`
  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-[120px_1fr] gap-x-4 gap-y-2 text-xs">
        <dt className="text-muted-foreground">Workflow</dt>
        <dd>
          <Link href={workflowHref} className="hover:underline">
            {binding?.target_name ?? config.workflow_id}
          </Link>
        </dd>
        <dt className="text-muted-foreground">Case events</dt>
        <dd>{config.event_types.map(eventLabel).join(", ") || muted}</dd>
        <dt className="text-muted-foreground">Tag allowlist</dt>
        <dd className="font-mono">
          {config.tag_filters.length ? config.tag_filters.join(", ") : muted}
        </dd>
        <dt className="text-muted-foreground">Case trigger ID</dt>
        <dd className="font-mono">{config.case_trigger_id}</dd>
      </dl>
      <p className="text-xs text-muted-foreground">
        This is the workflow&apos;s case trigger: turning it on or off here and
        on the workflow&apos;s Case triggers panel is the same change. Edit its
        case events and tag allowlist on the{" "}
        <Link href={workflowHref} className="underline">
          workflow page
        </Link>
        .
      </p>
    </div>
  )
}

const EDIT_CASE_TRIGGER_FORM_ID = "edit-case-trigger-form"

/**
 * The case events and tag allowlist of a case trigger with no workflow of its
 * own, shown read-only and edited in a dialog: no workflow page shows it.
 */
function StandaloneCaseTriggerSettings({
  workspaceId,
  trigger,
}: TriggerKindDetailsProps) {
  const canUpdate = useScopeCheck("trigger:update")
  const [editOpen, setEditOpen] = useState(false)
  if (trigger.config.kind !== "case_trigger") {
    return null
  }
  const config = trigger.config
  const muted = <span className="text-muted-foreground">None</span>
  return (
    <div className="space-y-4">
      <p className="text-xs text-muted-foreground">
        This case trigger has no workflow of its own. Each matching case event
        starts every online target above once.
      </p>
      <dl className="grid grid-cols-[120px_1fr] gap-x-4 gap-y-2 text-xs">
        <dt className="text-muted-foreground">Case events</dt>
        <dd>{config.event_types.map(eventLabel).join(", ") || muted}</dd>
        <dt className="text-muted-foreground">Tag allowlist</dt>
        <dd className="font-mono">
          {config.tag_filters.length ? config.tag_filters.join(", ") : muted}
        </dd>
        <dt className="text-muted-foreground">Case trigger ID</dt>
        <dd className="font-mono">{config.case_trigger_id}</dd>
      </dl>
      {canUpdate === true ? (
        <Button
          variant="outline"
          size="sm"
          className="h-7"
          onClick={() => setEditOpen(true)}
        >
          <PencilIcon className="mr-1 size-3.5" />
          Edit settings
        </Button>
      ) : null}
      {editOpen ? (
        <EditCaseTriggerDialog
          workspaceId={workspaceId}
          trigger={trigger}
          open={editOpen}
          onOpenChange={setEditOpen}
        />
      ) : null}
    </div>
  )
}

function EditCaseTriggerDialog({
  workspaceId,
  trigger,
  open,
  onOpenChange,
}: TriggerKindDetailsProps & {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { updateTrigger } = useTriggerMutations(workspaceId)
  const saved = trigger.config.kind === "case_trigger" ? trigger.config : null
  const [eventTypes, setEventTypes] = useState<CaseEventType[]>(
    saved?.event_types ?? []
  )
  const [tagFilters, setTagFilters] = useState<string[]>(
    saved?.tag_filters ?? []
  )
  const [formError, setFormError] = useState<string | null>(null)
  const disabled = updateTrigger.isPending

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setFormError(null)
    if (trigger.status === "online" && eventTypes.length === 0) {
      setFormError(
        "This trigger is online, so it needs at least one case event."
      )
      return
    }
    try {
      await updateTrigger.mutateAsync({
        triggerId: trigger.id,
        requestBody: {
          config: {
            kind: "case_trigger",
            event_types: eventTypes,
            tag_filters: tagFilters,
          },
        },
      })
      toast({ title: "Case trigger saved" })
      onOpenChange(false)
    } catch (error) {
      setFormError(describeTriggerError(error))
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && disabled) return
        onOpenChange(next)
      }}
    >
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Edit {trigger.name}</DialogTitle>
          <DialogDescription>
            Change which case events start this trigger&apos;s targets.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <form
            id={EDIT_CASE_TRIGGER_FORM_ID}
            className="space-y-4"
            onSubmit={handleSubmit}
          >
            <CaseEventsField
              value={eventTypes}
              onChange={setEventTypes}
              disabled={disabled}
            />
            <CaseTagFiltersField
              value={tagFilters}
              onChange={setTagFilters}
              disabled={disabled}
            />
            <TriggerFormError message={formError} />
          </form>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={EDIT_CASE_TRIGGER_FORM_ID}
            disabled={disabled}
          >
            {disabled ? "Saving..." : "Save"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
