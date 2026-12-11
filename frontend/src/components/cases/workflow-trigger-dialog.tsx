"use client"

import { ArrowUpRight } from "lucide-react"
import Link from "next/link"
import { useCallback, useMemo } from "react"
import type { ApiError, CaseRead, WorkflowRead } from "@/client"
import { workflowsGetWorkflow } from "@/client"
import {
  TRIGGER_SCROLL_AREA_CLASS,
  type TriggerFormValues,
  WorkflowTriggerForm,
} from "@/components/cases/workflow-trigger-form"
import { JsonViewWithControls } from "@/components/json-viewer"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Switch } from "@/components/ui/switch"
import { TooltipProvider } from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useReturnFocus } from "@/hooks/use-return-focus"
import { useWorkflowTriggerInputs } from "@/hooks/use-workflow-trigger-inputs"
import { useCreateManualWorkflowExecution } from "@/lib/hooks"
import { useQuery } from "@/lib/query"
import type { TracecatJsonSchema } from "@/lib/schema"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

type WorkflowWithSchema = WorkflowRead & {
  expects_schema?: TracecatJsonSchema | null
}

interface WorkflowTriggerDialogProps {
  caseData: CaseRead
  workflowId: string | null
  workflowTitle?: string | null
  defaultTriggerValues?: Record<string, unknown> | null
  taskId?: string
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function WorkflowTriggerDialog({
  caseData,
  workflowId,
  workflowTitle,
  defaultTriggerValues,
  taskId,
  open,
  onOpenChange,
}: WorkflowTriggerDialogProps) {
  const workspaceId = useWorkspaceId()
  const returnFocus = useReturnFocus()

  const { createExecution, createExecutionIsPending } =
    useCreateManualWorkflowExecution(workflowId || "")

  const {
    caseFieldDisplayNameById,
    caseFieldsRecord,
    fallbackInputs,
    groupCaseFields,
    setGroupCaseFields,
  } = useWorkflowTriggerInputs(caseData, taskId)

  // Without an input schema the saved defaults still seed the trigger payload.
  const schemalessInputs = useMemo(
    () => ({ ...(defaultTriggerValues ?? {}), ...fallbackInputs }),
    [defaultTriggerValues, fallbackInputs]
  )

  const { data: selectedWorkflowDetail } = useQuery<
    WorkflowWithSchema | null,
    ApiError
  >({
    enabled: Boolean(workspaceId && workflowId),
    queryKey: ["workflow-detail", workflowId],
    queryFn: async ({ queryKey }) => {
      if (!workspaceId) {
        return null
      }
      const queriedWorkflowId = queryKey[1] as string | null
      if (!queriedWorkflowId) {
        return null
      }
      const workflowDetail = await workflowsGetWorkflow({
        workspaceId,
        workflowId: queriedWorkflowId,
      })
      return workflowDetail as WorkflowWithSchema
    },
  })

  const triggerSchema = useMemo<TracecatJsonSchema | null>(() => {
    const schema = selectedWorkflowDetail?.expects_schema
    if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
      return null
    }
    if ("type" in schema && schema.type !== "object") {
      return null
    }
    return schema as TracecatJsonSchema
  }, [selectedWorkflowDetail])

  const effectiveGroupCaseFields = triggerSchema ? false : groupCaseFields

  const selectedWorkflowUrl =
    workspaceId && workflowId
      ? `/workspaces/${workspaceId}/workflows/${workflowId}`
      : null

  const selectedWorkflowName =
    selectedWorkflowDetail?.title ?? workflowTitle ?? "this workflow"

  const withTaskContextInputs = useCallback(
    (values: Record<string, unknown>) => ({
      ...values,
      case_id: caseData.id,
      ...(taskId ? { task_id: taskId } : {}),
    }),
    [caseData.id, taskId]
  )

  const showExecutionStartedToast = useCallback(() => {
    if (!workflowId || !selectedWorkflowUrl) {
      return
    }
    toast({
      title: "Workflow run started",
      description: (
        <Link
          href={selectedWorkflowUrl}
          target="_blank"
          rel="noopener noreferrer"
        >
          <div className="flex items-center space-x-1">
            <ArrowUpRight className="size-3" />
            <span>View workflow run</span>
          </div>
        </Link>
      ),
    })
  }, [selectedWorkflowUrl, workflowId])

  const handleSchemaSubmit = useCallback(
    async (values: TriggerFormValues) => {
      if (!workflowId) return
      await createExecution({
        workflow_id: workflowId,
        inputs: withTaskContextInputs(values),
        case_task_id: taskId ?? null,
      })
      showExecutionStartedToast()
      onOpenChange(false)
    },
    [
      createExecution,
      onOpenChange,
      showExecutionStartedToast,
      withTaskContextInputs,
      workflowId,
    ]
  )

  const handleTriggerWithoutSchema = useCallback(async () => {
    if (!workflowId) return
    await createExecution({
      workflow_id: workflowId,
      inputs: withTaskContextInputs(schemalessInputs),
      case_task_id: taskId ?? null,
    })
    showExecutionStartedToast()
    onOpenChange(false)
  }, [
    createExecution,
    schemalessInputs,
    onOpenChange,
    showExecutionStartedToast,
    withTaskContextInputs,
    workflowId,
  ])

  if (!workflowId) {
    return null
  }

  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent
        {...returnFocus}
        className="flex max-h-[85vh] max-w-2xl flex-col overflow-hidden [overflow-wrap:anywhere]"
      >
        <AlertDialogHeader>
          <AlertDialogTitle className="text-sm">
            {triggerSchema
              ? "Configure workflow inputs"
              : "Confirm workflow trigger"}
          </AlertDialogTitle>
          <AlertDialogDescription className="text-xs">
            {triggerSchema
              ? `Provide the inputs required by "${selectedWorkflowName}". Defaults are populated from the case where possible.`
              : `Are you sure you want to trigger "${selectedWorkflowName}" with the following inputs?`}
          </AlertDialogDescription>
        </AlertDialogHeader>
        {triggerSchema ? (
          <WorkflowTriggerForm
            schema={triggerSchema}
            caseId={caseData.id}
            caseFields={caseFieldsRecord}
            caseFieldDisplayNameById={caseFieldDisplayNameById}
            groupCaseFields={effectiveGroupCaseFields}
            defaultTriggerValues={defaultTriggerValues}
            taskId={taskId}
            onSubmit={handleSchemaSubmit}
            isSubmitting={createExecutionIsPending}
          />
        ) : (
          <>
            <ScrollArea className={cn(TRIGGER_SCROLL_AREA_CLASS, "mt-4")}>
              <div className="space-y-3 pr-3">
                <div className="flex items-center justify-between gap-3 rounded-md border border-border bg-muted/40 px-3 py-2">
                  <div className="space-y-1 text-xs">
                    <div className="font-medium">Group case fields</div>
                    <p className="text-[11px] text-muted-foreground">
                      Send case data under a single <code>case_fields</code>{" "}
                      object.
                    </p>
                  </div>
                  <Switch
                    checked={groupCaseFields}
                    onCheckedChange={(value) => setGroupCaseFields(value)}
                    className="h-4 w-8"
                  />
                </div>
                <TooltipProvider>
                  <JsonViewWithControls
                    src={schemalessInputs}
                    showControls={false}
                    defaultExpanded
                  />
                </TooltipProvider>
              </div>
            </ScrollArea>
            <AlertDialogFooter>
              <AlertDialogCancel className="text-xs">Cancel</AlertDialogCancel>
              <Button
                type="button"
                onClick={handleTriggerWithoutSchema}
                className="text-xs"
                disabled={createExecutionIsPending}
              >
                Submit
              </Button>
            </AlertDialogFooter>
          </>
        )}
      </AlertDialogContent>
    </AlertDialog>
  )
}
