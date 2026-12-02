"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import type React from "react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"

import "@radix-ui/react-dialog"

import {
  ActivityIcon,
  FileTextIcon,
  History,
  Info,
  LayoutListIcon,
  RotateCcw,
} from "lucide-react"
import { type DefaultValues, useForm } from "react-hook-form"
import { z } from "zod"
import {
  ApiError,
  type ExpectedField_Input,
  type RegistryLockEntryRead,
  type WorkflowDefinitionRead,
  type WorkflowRead,
  type WorkflowUpdate,
  workflowsValidateWorkflowEntrypoint,
} from "@/client"
import { ControlledYamlField } from "@/components/builder/panel/action-panel-fields"
import { WorkflowActivityFeed } from "@/components/builder/panel/workflow-activity-feed"
import { CopyButton } from "@/components/copy-button"
import { CenteredSpinner } from "@/components/loading/spinner"
import { ReadOnlyFieldset } from "@/components/managed/read-only-fieldset"
import { SimpleEditor } from "@/components/tiptap-templates/simple/simple-editor"
import { TunnelSelect } from "@/components/tunnels/tunnel-select"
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
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { Input } from "@/components/ui/input"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Separator } from "@/components/ui/separator"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  useRestoreWorkflowDefinition,
  useWorkflowDefinitions,
} from "@/hooks/use-workflow-definitions"
import {
  isRequestValidationErrorArray,
  type TracecatApiError,
} from "@/lib/errors"
import { getRelativeTime } from "@/lib/event-history"
import { useWorkflow } from "@/providers/workflow"

const createWorkflowUpdateFormSchema = (workspaceId: string) =>
  z
    .object({
      title: z
        .string()
        .trim()
        .min(3, { message: "Name must be at least 3 characters" })
        .max(100, { message: "Name cannot exceed 100 characters" }),
      alias: z
        .string()
        .max(100, { message: "Alias cannot exceed 100 characters" })
        .nullish(),
      // Config fields
      environment: z
        .string()
        .max(100, { message: "Environment cannot exceed 100 characters" })
        .optional(),
      tunnel: z.string().max(63).optional(),
      timeout: z
        .number()
        .min(0, { message: "Timeout must be at least 0 seconds" })
        .max(1209600, {
          message: "Timeout cannot exceed 14 days (1209600 seconds)",
        })
        .optional(),
      /* Input Schema */
      expects: z
        .record(
          z.string(),
          z
            .object({
              type: z.string().min(1, { message: "Type is required" }),
              description: z.string().nullable().optional(),
              default: z.unknown().nullable().optional(),
            })
            .refine((val): val is ExpectedField_Input => true)
        )
        .nullish(),
      returns: z.unknown().nullish(),
      /* Error Handler */
      error_handler: z
        .string()
        .max(100, { message: "Error handler cannot exceed 100 characters" })
        .nullish(),
    })
    .superRefine(async (values, ctx) => {
      if (!values.expects || Object.keys(values.expects).length === 0) {
        return
      }

      try {
        const { valid, errors } = await workflowsValidateWorkflowEntrypoint({
          workspaceId,
          requestBody: {
            expects: values.expects,
          },
        })

        if (!valid) {
          const messages = errors?.flatMap((error) => {
            if (!error?.detail || !Array.isArray(error.detail)) {
              return []
            }
            return error.detail.map((detail) => detail.msg).filter(Boolean)
          })

          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            path: ["expects"],
            message:
              messages && messages.length > 0
                ? messages.join("\n")
                : "Invalid trigger input definition.",
          })
        }
      } catch (error) {
        console.error("Failed to validate trigger inputs", error)
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["expects"],
          message: "Failed to validate trigger inputs. Please try again.",
        })
      }
    })

type WorkflowUpdateFormSchema = ReturnType<
  typeof createWorkflowUpdateFormSchema
>
type WorkflowUpdateForm = z.infer<WorkflowUpdateFormSchema>

const workflowReadmeSchema = z
  .string()
  .max(1000, { message: "README cannot exceed 1000 characters" })

type WorkflowPanelTab = "workflow" | "readme" | "versions" | "activity"

export function WorkflowPanel({
  workflow,
}: {
  workflow: WorkflowRead
}): React.JSX.Element {
  const [activeTab, setActiveTab] = useState<WorkflowPanelTab>("workflow")

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <Tabs
        defaultValue="workflow"
        value={activeTab}
        onValueChange={(value) => setActiveTab(value as WorkflowPanelTab)}
        className="flex h-full w-full flex-col"
      >
        <div className="w-full shrink-0">
          <div className="no-scrollbar flex items-center justify-start overflow-x-auto">
            <TabsList className="h-9 shrink-0 justify-start rounded-none bg-transparent p-0">
              <TabsTrigger
                className="flex h-full min-w-20 items-center justify-center rounded-none px-3 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
                value="workflow"
              >
                <LayoutListIcon className="mr-2 size-4" />
                <span>Workflow</span>
              </TabsTrigger>
              <TabsTrigger
                className="flex h-full min-w-20 items-center justify-center rounded-none px-3 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
                value="readme"
              >
                <FileTextIcon className="mr-2 size-4" />
                <span>README</span>
              </TabsTrigger>
              <TabsTrigger
                className="flex h-full min-w-20 items-center justify-center rounded-none px-3 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
                value="versions"
              >
                <History className="mr-2 size-4" />
                <span>Versions</span>
              </TabsTrigger>
              <TabsTrigger
                className="flex h-full min-w-20 items-center justify-center rounded-none px-3 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
                value="activity"
              >
                <ActivityIcon className="mr-2 size-4" />
                <span>Activity</span>
              </TabsTrigger>
            </TabsList>
          </div>
          <Separator />
        </div>
        <div className="flex-1 overflow-auto">
          <TabsContent value="workflow" className="mt-0 h-full">
            <WorkflowSettingsPanel workflow={workflow} />
          </TabsContent>
          <TabsContent value="readme" className="mt-0 h-full">
            <WorkflowReadmePanel workflow={workflow} />
          </TabsContent>
          <TabsContent value="versions" className="mt-0 h-full">
            <WorkflowVersionsPanel workflow={workflow} />
          </TabsContent>
          <TabsContent value="activity" className="mt-0 h-full">
            <div className="p-4">
              {activeTab === "activity" && (
                <WorkflowActivityFeed workflowId={workflow.id} />
              )}
            </div>
          </TabsContent>
        </div>
      </Tabs>
    </div>
  )
}

function WorkflowVersionsPanel({
  workflow,
}: {
  workflow: WorkflowRead
}): React.JSX.Element {
  const { workspaceId, workflowId, isReadOnly } = useWorkflow()
  const { definitions, definitionsIsLoading, definitionsError } =
    useWorkflowDefinitions(workspaceId, workflowId)
  const { restoreWorkflowDefinition, restoreWorkflowDefinitionIsPending } =
    useRestoreWorkflowDefinition(workspaceId, workflowId)
  const [confirmVersion, setConfirmVersion] = useState<number | null>(null)

  function handleRestore(version: number) {
    setConfirmVersion(version)
  }

  async function handleConfirmRestore() {
    if (confirmVersion === null) {
      return
    }
    const version = confirmVersion
    setConfirmVersion(null)
    await restoreWorkflowDefinition({ version })
  }

  return (
    <div className="flex h-full flex-col">
      <div className="flex h-10 items-center justify-between border-b px-3">
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <History className="size-3.5" />
          <span>Workflow history</span>
        </div>
        {workflow.version ? (
          <Badge variant="secondary">{`Current v${workflow.version}`}</Badge>
        ) : null}
      </div>
      <ScrollArea className="flex-1">
        <WorkflowVersionsHistory
          definitions={definitions}
          definitionsIsLoading={definitionsIsLoading}
          definitionsError={definitionsError}
          currentVersion={workflow.version ?? null}
          restorePending={restoreWorkflowDefinitionIsPending || isReadOnly}
          onRestore={handleRestore}
        />
      </ScrollArea>
      <AlertDialog
        open={confirmVersion !== null}
        onOpenChange={(open) => {
          if (!open) {
            setConfirmVersion(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Restore workflow version?</AlertDialogTitle>
            <AlertDialogDescription>
              {confirmVersion !== null
                ? `Restoring v${confirmVersion} will overwrite your current draft. Any uncommitted changes will be discarded.`
                : null}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void handleConfirmRestore()}>
              Restore
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

function WorkflowVersionsHistory({
  definitions,
  definitionsIsLoading,
  definitionsError,
  currentVersion,
  restorePending,
  onRestore,
}: {
  definitions?: WorkflowDefinitionRead[]
  definitionsIsLoading: boolean
  definitionsError: unknown
  currentVersion: number | null
  restorePending: boolean
  onRestore: (version: number) => void
}): React.JSX.Element {
  if (definitionsIsLoading) {
    return (
      <div className="flex items-center justify-center py-10">
        <CenteredSpinner />
      </div>
    )
  }

  if (definitionsError) {
    return (
      <div className="px-4 py-6 text-sm text-destructive">
        Failed to load workflow versions.
      </div>
    )
  }

  if (!definitions?.length) {
    return (
      <div className="flex h-full items-center justify-center px-4">
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <History />
            </EmptyMedia>
            <EmptyTitle>Versions</EmptyTitle>
            <EmptyDescription>
              Save the workflow to start tracking versions.
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      </div>
    )
  }

  const latestVersion = definitions[0]?.version ?? null

  return (
    <TooltipProvider>
      <div className="flex flex-col">
        {definitions.map((definition, index) => {
          const isCurrent = definition.version === currentVersion
          const isLatest = definition.version === latestVersion
          const registryLockEntries = getRegistryLockEntries(definition)
          const registryLockSummary =
            formatRegistryLockSummary(registryLockEntries)
          return (
            <div key={definition.id}>
              <div className="flex items-start gap-3 px-4 py-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="font-medium">{`v${definition.version}`}</span>
                    {isCurrent ? (
                      <Badge variant="secondary">Current</Badge>
                    ) : null}
                    {isLatest ? <Badge variant="outline">Latest</Badge> : null}
                  </div>
                  <div className="mt-1 text-xs text-muted-foreground">
                    {getRelativeTime(new Date(definition.created_at))}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    {registryLockSummary ? (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Badge
                            variant="outline"
                            className="max-w-full overflow-hidden truncate whitespace-nowrap font-mono font-normal"
                            tabIndex={0}
                            aria-label={`Registry lock: ${registryLockSummary}`}
                          >
                            {registryLockSummary}
                          </Badge>
                        </TooltipTrigger>
                        <TooltipContent className="max-w-sm">
                          <div className="space-y-1">
                            <div className="font-medium">Registry lock</div>
                            {registryLockEntries.map((entry) => (
                              <div
                                key={entry.origin}
                                className="break-all font-mono text-xs"
                              >
                                {`${entry.origin}@${entry.version}`}
                              </div>
                            ))}
                          </div>
                        </TooltipContent>
                      </Tooltip>
                    ) : (
                      <span className="text-xs text-muted-foreground">
                        No registry lock
                      </span>
                    )}
                  </div>
                </div>
                {!isCurrent ? (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="size-8"
                        disabled={restorePending}
                        onClick={() => onRestore(definition.version)}
                        aria-label={`Restore v${definition.version}`}
                      >
                        <RotateCcw className="size-3.5" />
                      </Button>
                    </TooltipTrigger>
                    <TooltipContent>Restore</TooltipContent>
                  </Tooltip>
                ) : null}
              </div>
              {index < definitions.length - 1 ? <Separator /> : null}
            </div>
          )
        })}
      </div>
    </TooltipProvider>
  )
}

function getRegistryLockEntries(
  definition: WorkflowDefinitionRead
): RegistryLockEntryRead[] {
  return definition.registry_lock_entries
}

function formatRegistryLockSummary(
  entries: RegistryLockEntryRead[]
): string | null {
  if (entries.length === 0) {
    return null
  }
  const [{ label }] = entries
  if (entries.length === 1) {
    return label
  }
  return `${label} +${entries.length - 1}`
}

function getWorkflowFormValues(
  workflow: WorkflowRead
): DefaultValues<WorkflowUpdateForm> {
  return {
    title: workflow.title,
    alias: workflow.alias,
    environment: workflow.config?.environment || "default",
    tunnel: workflow.config?.tunnel || undefined,
    timeout: workflow.config?.timeout || 0,
    // Use undefined for empty objects so the YAML editor shows empty instead of {}
    expects:
      workflow.expects && Object.keys(workflow.expects).length > 0
        ? workflow.expects
        : undefined,
    returns: workflow.returns,
    error_handler: workflow.error_handler || "",
  }
}

function WorkflowSettingsPanel({
  workflow,
}: {
  workflow: WorkflowRead
}): React.JSX.Element {
  const { updateWorkflow, workspaceId, isReadOnly } = useWorkflow()
  const workflowUpdateFormSchema = useMemo(
    () => createWorkflowUpdateFormSchema(workspaceId),
    [workspaceId]
  )
  const methods = useForm<WorkflowUpdateForm>({
    resolver: zodResolver(workflowUpdateFormSchema, undefined, {
      mode: "async",
    }),
    defaultValues: getWorkflowFormValues(workflow),
  })

  useEffect(() => {
    // Resync when the workflow changes outside this form (e.g. a breadcrumb
    // rename) so a later blur-save doesn't submit stale cached values.
    // keepDirtyValues preserves edits the user is still making here.
    methods.reset(getWorkflowFormValues(workflow), {
      keepDirtyValues: true,
      keepErrors: true,
    })
  }, [methods, workflow])

  const onSubmit = useCallback(
    async (values: WorkflowUpdateForm) => {
      console.log("Saving changes...", values)
      try {
        const updateData: WorkflowUpdate = {
          ...values,
          config: {
            environment: values.environment,
            tunnel: values.tunnel ?? null,
            timeout: values.timeout,
          },
        }

        await updateWorkflow(updateData)
      } catch (error) {
        if (error instanceof ApiError) {
          const apiError = error as TracecatApiError
          console.error("Application failed to validate action", apiError.body)

          // Set form errors from API validation errors
          if (isRequestValidationErrorArray(apiError.body.detail)) {
            const details = apiError.body.detail
            details.forEach((detail) => {
              methods.setError(detail.loc[1] as keyof WorkflowUpdateForm, {
                message: detail.msg,
              })
            })
          } else {
            console.error("Validation failed, unknown error", error)
            methods.setError("root", {
              message: `Validation failed, unknown error: ${JSON.stringify(
                apiError.body.detail
              )}`,
            })
          }
        } else {
          console.error("Validation failed, unknown error", error)
        }
      }
    },
    [updateWorkflow, methods]
  )

  const onPanelBlur = useCallback(async () => {
    // Managed workflows are read-only, so there is nothing to save.
    if (isReadOnly) {
      return
    }
    // Save whenever focus changes, regardless of where it's going
    const values = methods.getValues()

    // Parse values through zod schema first
    const result = await workflowUpdateFormSchema.safeParseAsync(values)
    if (result.success) {
      methods.clearErrors()
      await onSubmit(result.data)
    } else {
      console.warn("Validation failed:", result.error)
      // Set form errors with field name and message
      Object.entries(result.error.formErrors.fieldErrors).forEach(
        ([fieldName, error]) => {
          methods.setError(fieldName as keyof WorkflowUpdateForm, {
            type: "validation",
            message: error[0] || "Invalid value",
          })
        }
      )
    }
  }, [isReadOnly, methods, onSubmit, workflowUpdateFormSchema])

  return (
    <div onBlur={onPanelBlur} className="flex h-full flex-col">
      <Form {...methods}>
        <form
          onSubmit={methods.handleSubmit(onSubmit)}
          className="flex flex-1 flex-col overflow-auto"
        >
          {/* All other fields in one flat section */}
          <ReadOnlyFieldset
            readOnly={isReadOnly}
            className="flex flex-col gap-6 overflow-y-auto px-4 pb-32 pt-4"
          >
            {/* Name */}
            <FormField
              control={methods.control}
              name="title"
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="flex items-center text-xs">
                    <HoverCard openDelay={100} closeDelay={100}>
                      <HoverCardTrigger asChild className="hover:border-none">
                        <Info className="mr-1 size-3 stroke-muted-foreground" />
                      </HoverCardTrigger>
                      <HoverCardContent
                        className="w-[300px] p-3 font-mono text-xs tracking-tight"
                        side="left"
                        sideOffset={20}
                      >
                        <div className="w-full space-y-4">
                          <div className="flex w-full items-center justify-between text-muted-foreground">
                            <span className="font-mono text-sm font-semibold">
                              Workflow name
                            </span>
                          </div>
                          <span className="text-muted-foreground">
                            A human-readable name for the workflow. Must be at
                            least 3 characters and less than 100 characters.
                          </span>
                        </div>
                      </HoverCardContent>
                    </HoverCard>
                    <span>Name</span>
                  </FormLabel>
                  <FormControl>
                    <Input
                      className="text-xs"
                      placeholder="Name your workflow..."
                      {...field}
                      value={field.value || ""}
                      onChange={field.onChange}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Alias */}
            <FormField
              control={methods.control}
              name="alias"
              render={({ field }) => (
                <FormItem>
                  <div className="flex items-center gap-2">
                    <FormLabel className="flex items-center text-xs">
                      <HoverCard openDelay={100} closeDelay={100}>
                        <HoverCardTrigger asChild className="hover:border-none">
                          <Info className="mr-1 size-3 stroke-muted-foreground" />
                        </HoverCardTrigger>
                        <HoverCardContent
                          className="w-[300px] p-3 font-mono text-xs tracking-tight"
                          side="left"
                          sideOffset={20}
                        >
                          <div className="w-full space-y-4">
                            <div className="flex w-full items-center justify-between text-muted-foreground">
                              <span className="font-mono text-sm font-semibold">
                                Workflow alias
                              </span>
                              <span className="text-xs text-muted-foreground/80">
                                (optional)
                              </span>
                            </div>
                            <span className="text-muted-foreground">
                              A unique identifier for the workflow that can be
                              used instead of the workflow ID. Must be unique
                              within your workspace.
                            </span>
                          </div>
                        </HoverCardContent>
                      </HoverCard>
                      <span>Alias</span>
                    </FormLabel>
                    {field.value && (
                      <CopyButton
                        value={field.value}
                        toastMessage="Copied workflow alias to clipboard"
                      />
                    )}
                  </div>
                  <FormControl>
                    <Input
                      className="text-xs"
                      placeholder="Unique identifier for this workflow"
                      {...field}
                      value={field.value || ""}
                      onChange={(e) => field.onChange(e.target.value || null)}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Error handler */}
            <FormField
              control={methods.control}
              name="error_handler"
              render={({ field }) => (
                <FormItem>
                  <div className="flex items-center gap-2">
                    <FormLabel className="flex items-center text-xs">
                      <HoverCard openDelay={100} closeDelay={100}>
                        <HoverCardTrigger asChild className="hover:border-none">
                          <Info className="mr-1 size-3 stroke-muted-foreground" />
                        </HoverCardTrigger>
                        <HoverCardContent
                          className="w-[300px] p-3 font-mono text-xs tracking-tight"
                          side="left"
                          sideOffset={20}
                        >
                          <div className="w-full space-y-4">
                            <div className="flex w-full items-center justify-between text-muted-foreground">
                              <span className="font-mono text-sm font-semibold">
                                Error handler workflow
                              </span>
                              <span className="text-xs text-muted-foreground/80">
                                (optional)
                              </span>
                            </div>
                            <span className="text-muted-foreground">
                              The ID or alias of another workflow to run when
                              this workflow encounters an error.
                            </span>
                          </div>
                        </HoverCardContent>
                      </HoverCard>
                      <span>Error workflow</span>
                    </FormLabel>
                    {field.value && (
                      <CopyButton
                        value={field.value}
                        toastMessage="Copied error workflow to clipboard"
                      />
                    )}
                  </div>
                  <FormControl>
                    <Input
                      className="text-xs"
                      placeholder="Workflow to run when an error occurs."
                      {...field}
                      value={field.value || ""}
                      onChange={field.onChange}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Tunnel */}
            <FormField
              name="tunnel"
              control={methods.control}
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="text-xs">Default tunnel</FormLabel>
                  <FormControl>
                    <TunnelSelect
                      value={field.value}
                      onChange={(value) => {
                        field.onChange(value)
                        void methods.handleSubmit(onSubmit)()
                      }}
                      noneLabel="No tunnel"
                    />
                  </FormControl>
                  <FormDescription className="text-xs">
                    Route HTTP(S) traffic from every action through this tunnel
                    unless the action sets its own.
                  </FormDescription>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Environment */}
            <FormField
              name="environment"
              control={methods.control}
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="flex items-center text-xs">
                    <HoverCard openDelay={100} closeDelay={100}>
                      <HoverCardTrigger asChild className="hover:border-none">
                        <Info className="mr-1 size-3 stroke-muted-foreground" />
                      </HoverCardTrigger>
                      <HoverCardContent
                        className="w-[300px] p-3 font-mono text-xs tracking-tight"
                        side="left"
                        sideOffset={20}
                      >
                        <div className="w-full space-y-4">
                          <div className="flex w-full items-center justify-between text-muted-foreground">
                            <span className="font-mono text-sm font-semibold">
                              Environment
                            </span>
                            <span className="text-xs text-muted-foreground/80">
                              (optional)
                            </span>
                          </div>
                          <span className="text-muted-foreground">
                            The workflow&apos;s target execution environment.
                            Defaults to &quot;default&quot;.
                          </span>
                        </div>
                      </HoverCardContent>
                    </HoverCard>
                    <span>Environment</span>
                  </FormLabel>
                  <FormControl>
                    <Input
                      className="text-xs"
                      placeholder="default"
                      {...field}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Timeout */}
            <FormField
              name="timeout"
              control={methods.control}
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="flex items-center text-xs">
                    <HoverCard openDelay={100} closeDelay={100}>
                      <HoverCardTrigger asChild className="hover:border-none">
                        <Info className="mr-1 size-3 stroke-muted-foreground" />
                      </HoverCardTrigger>
                      <HoverCardContent
                        className="w-[300px] p-3 font-mono text-xs tracking-tight"
                        side="left"
                        sideOffset={20}
                      >
                        <div className="w-full space-y-4">
                          <div className="flex w-full items-center justify-between text-muted-foreground">
                            <span className="font-mono text-sm font-semibold">
                              Timeout
                            </span>
                            <span className="text-xs text-muted-foreground/80">
                              (optional)
                            </span>
                          </div>
                          <span className="text-muted-foreground">
                            The maximum number of seconds to wait for the
                            workflow to complete. If set to 0, the workflow will
                            not timeout. Defaults to 0 (unlimited).
                          </span>
                        </div>
                      </HoverCardContent>
                    </HoverCard>
                    <span>Timeout (seconds)</span>
                  </FormLabel>
                  <FormControl>
                    <Input
                      type="number"
                      className="text-xs"
                      placeholder="0 (unlimited)"
                      value={field.value || ""}
                      onChange={(e) =>
                        field.onChange(
                          e.target.value ? parseInt(e.target.value) : undefined
                        )
                      }
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            {/* Input schema */}
            <FormItem>
              <FormLabel className="flex items-center text-xs">
                <HoverCard openDelay={100} closeDelay={100}>
                  <HoverCardTrigger asChild className="hover:border-none">
                    <Info className="mr-1 size-3 stroke-muted-foreground" />
                  </HoverCardTrigger>
                  <HoverCardContent
                    className="w-[300px] p-3 font-mono text-xs tracking-tight"
                    side="left"
                    sideOffset={20}
                  >
                    <WorkflowInputSchemaTooltip />
                  </HoverCardContent>
                </HoverCard>
                <span>Input schema</span>
              </FormLabel>
              <ControlledYamlField fieldName="expects" hideType />
            </FormItem>

            {/* Output schema */}
            <FormItem>
              <FormLabel className="flex items-center text-xs">
                <HoverCard openDelay={100} closeDelay={100}>
                  <HoverCardTrigger asChild className="hover:border-none">
                    <Info className="mr-1 size-3 stroke-muted-foreground" />
                  </HoverCardTrigger>
                  <HoverCardContent
                    className="w-[300px] p-3 font-mono text-xs tracking-tight"
                    side="left"
                    sideOffset={20}
                  >
                    <WorkflowReturnValueTooltip />
                  </HoverCardContent>
                </HoverCard>
                <span>Output schema</span>
              </FormLabel>
              <ControlledYamlField fieldName="returns" hideType />
            </FormItem>
          </ReadOnlyFieldset>
        </form>
      </Form>
    </div>
  )
}

function WorkflowReadmePanel({
  workflow,
}: {
  workflow: WorkflowRead
}): React.JSX.Element {
  const { updateWorkflow, isReadOnly } = useWorkflow()
  const [value, setValue] = useState(workflow.description ?? "")
  const [isSaving, setIsSaving] = useState(false)
  const savedValueRef = useRef(workflow.description ?? "")
  const containerRef = useRef<HTMLDivElement>(null)
  const isTooLong = value.length > 1000

  useEffect(() => {
    const nextValue = workflow.description ?? ""
    const previousValue = savedValueRef.current
    savedValueRef.current = nextValue
    setValue((current) => (current === previousValue ? nextValue : current))
  }, [workflow.description, workflow.id])

  const persistReadme = useCallback(async () => {
    if (isSaving || isReadOnly) {
      return
    }

    const nextValue = value ?? ""
    if (nextValue === savedValueRef.current) {
      return
    }

    if (isTooLong) {
      return
    }

    const result = workflowReadmeSchema.safeParse(nextValue)
    if (!result.success) {
      return
    }

    setIsSaving(true)
    try {
      await updateWorkflow({ description: result.data })
      savedValueRef.current = result.data
    } finally {
      setIsSaving(false)
    }
  }, [isReadOnly, isSaving, isTooLong, updateWorkflow, value])

  const handleContainerBlur = useCallback(
    (event: React.FocusEvent<HTMLDivElement>) => {
      const container = containerRef.current
      const nextTarget = event.relatedTarget as Node | null
      if (!container || !nextTarget || !container.contains(nextTarget)) {
        void persistReadme()
      }
    },
    [persistReadme]
  )

  const toolbarStatus = isTooLong ? (
    <span className="text-xs text-destructive">Max 1000 characters</span>
  ) : isSaving ? (
    <span className="text-xs text-muted-foreground">Saving...</span>
  ) : null

  return (
    <div
      ref={containerRef}
      onBlur={handleContainerBlur}
      className="flex h-full flex-col overflow-auto p-4"
    >
      <div className="mb-4 space-y-1">
        <h4 className="text-xs text-muted-foreground">
          Edit workflow description
        </h4>
      </div>
      <ReadOnlyFieldset
        readOnly={isReadOnly}
        className="min-h-[300px] flex-1 rounded-md border border-input bg-background [&_.simple-editor-content_.tiptap.ProseMirror.simple-editor]:p-3"
      >
        <SimpleEditor
          value={value}
          editable={!isReadOnly}
          onChange={setValue}
          onSave={() => void persistReadme()}
          placeholder="Type some markdown here to start writing your README."
          toolbarStatus={toolbarStatus}
          className="h-full"
          style={{ height: "100%" }}
        />
      </ReadOnlyFieldset>
    </div>
  )
}

function WorkflowReturnValueTooltip() {
  return (
    <div className="flex w-full flex-col space-y-4">
      <div className="flex w-full items-center justify-between text-muted-foreground">
        <span className="font-mono text-sm font-semibold">Output schema</span>
        <span className="text-xs text-muted-foreground/80">(optional)</span>
      </div>
      <span className="w-full text-muted-foreground">
        Define the data returned by the workflow. Accepts static values and
        expressions. Use expressions to reference specific action outputs.
      </span>
      <span className="w-full text-muted-foreground">
        Usage example in expressions:
      </span>
      <div className="rounded-md border bg-muted-foreground/10 p-2">
        <pre className="text-xs text-foreground/70">
          {"${{ ACTIONS.my_action.result }}"}
        </pre>
      </div>
    </div>
  )
}

const exampleExpects = `\
my_param:
  type: str
  description: This is a string
  default: My default value

my_list:
  type: list[int]
  description: This is a list of integers without a default value

my_union:
  type: str | int | None
  description: This is a union of a string, an integer, and None
`
function WorkflowInputSchemaTooltip() {
  return (
    <div className="flex w-full flex-col space-y-4">
      <div className="flex w-full items-center justify-between text-muted-foreground">
        <span className="font-mono text-sm font-semibold">Input schema</span>
        <span className="text-xs text-muted-foreground/80">(optional)</span>
      </div>
      <span className="w-full text-muted-foreground">
        Define the workflow input schema. This will be used to validate the
        trigger inputs to the workflow.
      </span>
      <span className="w-full text-muted-foreground">
        Passing a default value makes the field optional.
      </span>
      <span className="w-full text-muted-foreground">Usage example:</span>
      <div className="rounded-md border bg-muted-foreground/10 p-2">
        <pre className="text-wrap text-xs text-foreground/70">
          {exampleExpects}
        </pre>
      </div>
    </div>
  )
}
