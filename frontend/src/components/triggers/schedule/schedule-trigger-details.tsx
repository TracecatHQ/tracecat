"use client"

import { PencilIcon } from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type { TriggerRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { formatScheduleInputs } from "@/components/schedules/schedule-form-fields"
import { ScheduleTriggerForm } from "@/components/triggers/schedule/schedule-trigger-form"
import type {
  TriggerConfig,
  TriggerKindDetailsProps,
} from "@/components/triggers/trigger-kind-types"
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
import { durationToHumanReadable } from "@/lib/time"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

const EDIT_SCHEDULE_TRIGGER_FORM_ID = "edit-schedule-trigger-form"

/**
 * "0 9 * * *" or "Every 1 hour", for the list and the detail page. A schedule
 * that `/schedules` left with both shows both: which one runs depends on which
 * was set last, which the row doesn't record.
 */
export function describeSchedule(trigger: TriggerRead): string {
  if (trigger.config.kind !== "schedule") {
    return ""
  }
  const { cron, every } = trigger.config
  const interval = every ? `Every ${humanDuration(every)}` : ""
  if (cron && interval) {
    return `${cron} or ${interval.toLowerCase()}`
  }
  return cron || interval
}

function humanDuration(duration: string): string {
  try {
    return durationToHumanReadable(duration)
  } catch {
    return duration
  }
}

function formatDate(value?: string | null): string | null {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

/** The settings of a schedule trigger, and the dialog that edits them. */
export function ScheduleTriggerDetails({
  workspaceId,
  trigger,
}: TriggerKindDetailsProps) {
  const canUpdateTriggers = useScopeCheck("trigger:update")
  const canUpdateSchedules = useScopeCheck("schedule:update")
  const [editOpen, setEditOpen] = useState(false)

  if (trigger.config.kind !== "schedule") {
    return null
  }
  const config = trigger.config
  const [binding] = trigger.bindings
  const muted = <span className="text-muted-foreground">None</span>
  const formattedInputs = formatScheduleInputs(config.inputs)
  const canEdit = canUpdateTriggers === true && canUpdateSchedules === true

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-[120px_1fr] gap-x-4 gap-y-2 text-xs">
        <dt className="text-muted-foreground">Workflow</dt>
        <dd>
          {binding ? (
            <Link
              href={`/workspaces/${workspaceId}/workflows/${workflowUuidToShortId(binding.target_id)}`}
              className="hover:underline"
            >
              {binding.target_name}
            </Link>
          ) : (
            muted
          )}
        </dd>
        <dt className="text-muted-foreground">Runs</dt>
        <dd className={config.cron ? "font-mono" : undefined}>
          {describeSchedule(trigger) || muted}
        </dd>
        <dt className="text-muted-foreground">Workflow inputs</dt>
        <dd className="min-w-0">
          {formattedInputs ? (
            <pre className="max-h-48 overflow-auto rounded-md border bg-muted/40 px-2.5 py-2 font-mono text-xs text-foreground">
              {formattedInputs}
            </pre>
          ) : (
            muted
          )}
        </dd>
        {config.offset ? (
          <>
            <dt className="text-muted-foreground">Offset</dt>
            <dd>{humanDuration(config.offset)}</dd>
          </>
        ) : null}
        <dt className="text-muted-foreground">Starts</dt>
        <dd>{formatDate(config.start_at) ?? muted}</dd>
        <dt className="text-muted-foreground">Ends</dt>
        <dd>{formatDate(config.end_at) ?? muted}</dd>
        <dt className="text-muted-foreground">Timeout</dt>
        <dd>{config.timeout ? `${config.timeout} s` : muted}</dd>
        <dt className="text-muted-foreground">Schedule ID</dt>
        <dd className="font-mono">{config.schedule_id}</dd>
      </dl>
      {canEdit ? (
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
      <p className="text-xs text-muted-foreground">
        This is the workflow&apos;s schedule: changes here and on the
        workflow&apos;s Schedules panel are the same change.
      </p>
      {editOpen ? (
        <EditScheduleTriggerDialog
          workspaceId={workspaceId}
          trigger={trigger}
          open={editOpen}
          onOpenChange={setEditOpen}
        />
      ) : null}
    </div>
  )
}

function EditScheduleTriggerDialog({
  workspaceId,
  trigger,
  open,
  onOpenChange,
}: {
  workspaceId: string
  trigger: TriggerRead
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { updateTrigger } = useTriggerMutations(workspaceId)
  const [saving, setSaving] = useState(false)

  if (trigger.config.kind !== "schedule") {
    return null
  }

  async function handleSave(resolveConfig: () => Promise<TriggerConfig>) {
    setSaving(true)
    try {
      const config = await resolveConfig()
      await updateTrigger.mutateAsync({
        triggerId: trigger.id,
        requestBody: { config },
      })
    } finally {
      setSaving(false)
    }
    onOpenChange(false)
    toast({ title: "Trigger updated" })
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && saving) return
        onOpenChange(next)
      }}
    >
      <DialogContent size="lg" className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Edit {trigger.name}</DialogTitle>
          <DialogDescription>
            Update the schedule timing and workflow inputs for this trigger.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <ScheduleTriggerForm
            formId={EDIT_SCHEDULE_TRIGGER_FORM_ID}
            pending={saving}
            onSubmit={handleSave}
            initial={trigger.config}
          />
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={EDIT_SCHEDULE_TRIGGER_FORM_ID}
            disabled={saving}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
