"use client"

import { ArrowLeftIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { useState } from "react"
import type { ScheduleRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  ScheduleFormFields,
  type ScheduleInputs,
  scheduleInputsToSettings,
  useScheduleForm,
} from "@/components/schedules/schedule-form-fields"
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
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Form } from "@/components/ui/form"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useSchedules } from "@/lib/hooks"
import { durationToHumanReadable } from "@/lib/time"
import { useWorkspaceId } from "@/providers/workspace-id"

const SCHEDULE_FORM_ID = "workflow-schedule-form"

type SchedulesDialogView =
  | { kind: "list" }
  | { kind: "new" }
  | { kind: "edit"; schedule: ScheduleRead }

/** "Every 15 minutes" or the cron expression of a schedule. */
export function describeScheduleTiming(
  schedule: Pick<ScheduleRead, "cron" | "every">
): string {
  if (schedule.cron) {
    return schedule.cron
  }
  if (!schedule.every) {
    return "No timing set"
  }
  try {
    return `Every ${durationToHumanReadable(schedule.every)}`
  } catch {
    return `Every ${schedule.every}`
  }
}

/** "Inputs: env, limit · 60s timeout" summary line of a schedule. */
export function describeScheduleDetails(
  schedule: Pick<ScheduleRead, "inputs" | "timeout">
): string {
  const keys = Object.keys(schedule.inputs ?? {})
  const parts = [keys.length > 0 ? `Inputs: ${keys.join(", ")}` : "No inputs"]
  if (schedule.timeout) {
    parts.push(`${schedule.timeout}s timeout`)
  }
  return parts.join(" · ")
}

/** Props for {@link SchedulesDialog}. */
export interface SchedulesDialogProps {
  workflowId: string
  /** The workflow's expected inputs, used to prefill the inputs editor. */
  expectedInputs?: Record<string, unknown> | null
  /** False when the workflow has no saved version to schedule yet. */
  canCreate?: boolean
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * The one place to manage a workflow's schedules: lists them, and creates or
 * edits one (timing and workflow inputs) without leaving the dialog.
 */
export function SchedulesDialog({
  workflowId,
  expectedInputs,
  canCreate = true,
  open,
  onOpenChange,
}: SchedulesDialogProps) {
  const workspaceId = useWorkspaceId()
  const {
    schedules,
    schedulesIsLoading,
    schedulesError,
    createSchedule,
    updateSchedule,
    deleteSchedule,
  } = useSchedules(workflowId)
  const canCreateSchedule = useScopeCheck("schedule:create") === true
  const canUpdateSchedule = useScopeCheck("schedule:update") === true
  const canDeleteSchedule = useScopeCheck("schedule:delete") === true
  const [view, setView] = useState<SchedulesDialogView>({ kind: "list" })
  const [saving, setSaving] = useState(false)
  const [deleting, setDeleting] = useState<ScheduleRead | null>(null)

  const handleOpenChange = (next: boolean) => {
    if (!next && saving) return
    if (!next) setView({ kind: "list" })
    onOpenChange(next)
  }

  const handleSubmit = async (values: ScheduleInputs) => {
    setSaving(true)
    try {
      if (view.kind === "edit") {
        await updateSchedule({
          workspaceId,
          scheduleId: view.schedule.id,
          requestBody: scheduleInputsToSettings(values, { clearUnset: true }),
        })
      } else {
        await createSchedule({
          workspaceId,
          requestBody: {
            workflow_id: workflowId,
            ...scheduleInputsToSettings(values),
          },
        })
      }
      setView({ kind: "list" })
    } catch (error) {
      // The mutation already shows an error toast; keep the form open.
      console.error("Failed to save schedule", error)
    } finally {
      setSaving(false)
    }
  }

  let title = "Schedules"
  let description = "Run this workflow on a schedule, with its own inputs."
  if (view.kind === "new") {
    title = "New schedule"
    description = "Set when the workflow runs and the inputs it runs with."
  } else if (view.kind === "edit") {
    title = canUpdateSchedule ? "Edit schedule" : "Schedule"
    description = canUpdateSchedule
      ? "Change when the workflow runs and the inputs it runs with."
      : "When the workflow runs and the inputs it runs with."
  }

  const readOnly = view.kind === "edit" && !canUpdateSchedule

  let body: React.ReactNode
  if (view.kind !== "list") {
    body = (
      <div className="space-y-4">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="-ml-2 h-6 px-2 text-xs text-muted-foreground"
          disabled={saving}
          onClick={() => setView({ kind: "list" })}
        >
          <ArrowLeftIcon className="mr-1 size-3.5" />
          All schedules
        </Button>
        <ScheduleEditor
          key={view.kind === "edit" ? view.schedule.id : "new"}
          schedule={view.kind === "edit" ? view.schedule : undefined}
          expectedInputs={expectedInputs}
          disabled={saving || readOnly}
          readOnly={readOnly}
          onSubmit={handleSubmit}
        />
      </div>
    )
  } else if (schedulesIsLoading) {
    body = <CenteredSpinner />
  } else if (schedulesError || !schedules) {
    body = (
      <AlertNotification level="error" message="Failed to load schedules." />
    )
  } else if (schedules.length === 0) {
    body = (
      <div className="flex h-full min-h-40 flex-col items-center justify-center gap-1 text-center">
        <p className="text-sm font-medium">No schedules yet</p>
        <p className="text-xs text-muted-foreground">
          {canCreate
            ? "Add a schedule to run this workflow automatically."
            : "Save the workflow before adding a schedule."}
        </p>
      </div>
    )
  } else {
    body = (
      <ul className="divide-y rounded-md border">
        {schedules.map((schedule) => (
          <li key={schedule.id} className="flex items-center gap-3 px-3 py-2">
            <button
              type="button"
              className="min-w-0 flex-1 text-left"
              onClick={() => setView({ kind: "edit", schedule })}
            >
              <p
                className={
                  schedule.cron
                    ? "truncate font-mono text-xs"
                    : "truncate text-xs font-medium"
                }
              >
                {describeScheduleTiming(schedule)}
              </p>
              <p className="truncate text-xs text-muted-foreground">
                {describeScheduleDetails(schedule)}
              </p>
            </button>
            {canUpdateSchedule ? (
              <>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 text-xs"
                  onClick={() => setView({ kind: "edit", schedule })}
                >
                  Edit
                </Button>
                <Switch
                  aria-label={
                    schedule.status === "online"
                      ? "Pause schedule"
                      : "Resume schedule"
                  }
                  checked={schedule.status === "online"}
                  onCheckedChange={(checked) =>
                    void updateSchedule({
                      workspaceId,
                      scheduleId: schedule.id,
                      requestBody: { status: checked ? "online" : "offline" },
                    }).catch(() => undefined)
                  }
                />
              </>
            ) : (
              <span className="text-xs capitalize text-muted-foreground">
                {schedule.status}
              </span>
            )}
            {canDeleteSchedule ? (
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7 text-muted-foreground hover:text-destructive"
                aria-label="Delete schedule"
                onClick={() => setDeleting(schedule)}
              >
                <Trash2Icon className="size-3.5" />
              </Button>
            ) : null}
          </li>
        ))}
      </ul>
    )
  }

  let footer: React.ReactNode = null
  if (view.kind === "list") {
    footer = canCreateSchedule ? (
      <Button
        size="sm"
        disabled={!canCreate}
        onClick={() => {
          if (!canCreate) {
            toast({
              title: "Save the workflow first",
              description: "A schedule runs the workflow's saved version.",
            })
            return
          }
          setView({ kind: "new" })
        }}
      >
        <PlusIcon className="mr-1 size-3.5" />
        Add schedule
      </Button>
    ) : null
  } else if (!readOnly) {
    footer = (
      <Button size="sm" type="submit" form={SCHEDULE_FORM_ID} disabled={saving}>
        {view.kind === "edit" ? "Save" : "Create schedule"}
      </Button>
    )
  }

  return (
    <>
      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent size="lg">
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            <DialogDescription>{description}</DialogDescription>
          </DialogHeader>
          <DialogBody>{body}</DialogBody>
          {footer ? <DialogFooter>{footer}</DialogFooter> : null}
        </DialogContent>
      </Dialog>
      <AlertDialog
        open={deleting !== null}
        onOpenChange={(next) => {
          if (!next) setDeleting(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete schedule</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete this schedule? This action cannot
              be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (!deleting) return
                void deleteSchedule({
                  workspaceId,
                  scheduleId: deleting.id,
                }).catch(() => undefined)
              }}
            >
              Confirm
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

function ScheduleEditor({
  schedule,
  expectedInputs,
  disabled,
  readOnly,
  onSubmit,
}: {
  schedule?: ScheduleRead
  expectedInputs?: Record<string, unknown> | null
  disabled: boolean
  readOnly: boolean
  onSubmit: (values: ScheduleInputs) => Promise<void>
}) {
  const form = useScheduleForm(schedule)
  return (
    <Form {...form}>
      <form id={SCHEDULE_FORM_ID} onSubmit={form.handleSubmit(onSubmit)}>
        <fieldset disabled={disabled}>
          <ScheduleFormFields
            form={form}
            expectedInputs={expectedInputs}
            readOnly={readOnly}
          />
        </fieldset>
      </form>
    </Form>
  )
}
