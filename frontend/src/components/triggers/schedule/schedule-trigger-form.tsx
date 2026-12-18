"use client"

import { useState } from "react"
import { type ScheduleTriggerConfigRead, workflowsGetWorkflow } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  ScheduleFormFields,
  type ScheduleInputs,
  scheduleInputsToSettings,
  useScheduleForm,
} from "@/components/schedules/schedule-form-fields"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import type { TriggerKindFormProps } from "@/components/triggers/trigger-kind-types"
import { Form } from "@/components/ui/form"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useWorkflowManager } from "@/lib/hooks"
import { useQuery } from "@/lib/query"
import { workflowUuidToShortId } from "@/lib/workflow-ids"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Props for {@link ScheduleTriggerForm}. */
export interface ScheduleTriggerFormProps extends TriggerKindFormProps {
  /** Existing config when editing an existing schedule trigger. */
  initial?: ScheduleTriggerConfigRead
}

/**
 * Settings for a schedule trigger: the workflow it runs (on create), then the
 * same schedule and workflow-input fields as the workflow page's schedule
 * dialogs.
 */
export function ScheduleTriggerForm({
  formId,
  pending,
  onSubmit,
  initial,
}: ScheduleTriggerFormProps) {
  const workspaceId = useWorkspaceId()
  const canReadWorkflows = useScopeCheck("workflow:read")
  const { workflows, workflowsLoading } = useWorkflowManager(undefined, {
    listEnabled: !initial && canReadWorkflows === true,
  })
  const form = useScheduleForm(initial)
  const [workflowId, setWorkflowId] = useState(initial?.workflow_id ?? "")
  const [formError, setFormError] = useState<string | null>(null)

  const selectedWorkflowShortId = workflowId
    ? workflowUuidToShortId(workflowId)
    : ""
  const { data: selectedWorkflow } = useQuery({
    enabled: Boolean(
      workspaceId && selectedWorkflowShortId && canReadWorkflows === true
    ),
    queryKey: ["workflow-detail", workspaceId, selectedWorkflowShortId],
    queryFn: async () =>
      await workflowsGetWorkflow({
        workspaceId,
        workflowId: selectedWorkflowShortId,
      }),
    meta: { suppressErrorToast: true },
  })

  // A schedule runs the saved definition, so a never-saved workflow can't
  // have one.
  const saved = (workflows ?? []).filter((workflow) => workflow.version)
  let placeholder = "Select a workflow"
  if (workflowsLoading) {
    placeholder = "Loading workflows…"
  } else if (canReadWorkflows !== true) {
    placeholder = "You can't list workflows"
  } else if (saved.length === 0) {
    placeholder = "No saved workflows yet"
  }

  async function handleSubmit(values: ScheduleInputs) {
    setFormError(null)
    if (!workflowId) {
      setFormError("Pick a workflow.")
      return
    }
    try {
      await onSubmit(async () => ({
        kind: "schedule",
        workflow_id: workflowId,
        ...scheduleInputsToSettings(values, { clearUnset: Boolean(initial) }),
      }))
    } catch (error) {
      setFormError(describeTriggerError(error))
    }
  }

  return (
    <Form {...form}>
      <form
        id={formId}
        className="space-y-4"
        onSubmit={form.handleSubmit(handleSubmit)}
      >
        {!initial ? (
          <div className="space-y-2">
            <Label className="text-xs">Workflow</Label>
            <Select
              value={workflowId}
              onValueChange={setWorkflowId}
              disabled={pending || workflowsLoading}
            >
              <SelectTrigger className="h-8 text-xs" aria-label="Workflow">
                <SelectValue placeholder={placeholder} />
              </SelectTrigger>
              <SelectContent>
                {saved.map((workflow) => (
                  <SelectItem
                    key={workflow.id}
                    value={workflow.id}
                    className="text-xs"
                  >
                    {workflow.title}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <p className="text-xs text-muted-foreground">
              The schedule runs this workflow&apos;s saved version. It also
              shows on the workflow&apos;s Schedules panel.
            </p>
          </div>
        ) : null}
        <fieldset disabled={pending} className="space-y-4">
          <ScheduleFormFields
            form={form}
            expectedInputs={selectedWorkflow?.expects}
          />
        </fieldset>
        {formError ? (
          <p className="whitespace-pre-line text-xs text-destructive">
            {formError}
          </p>
        ) : null}
      </form>
    </Form>
  )
}
