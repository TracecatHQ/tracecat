"use client"

import { type FormEvent, useState } from "react"
import { stringify } from "yaml"
import type {
  ApiError,
  ResponseActionCall,
  ResponseActionCallRead,
  ResponseActionKind,
  ResponseActionRead,
} from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import {
  parseResponseActionAgent,
  ResponseActionAgentFields,
  type ResponseActionAgentValue,
  submitOnModEnter,
} from "@/components/response-actions/response-action-agent-fields"
import { parseResponseActionInputs } from "@/components/response-actions/response-action-inputs-dialog"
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
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { toast } from "@/components/ui/use-toast"
import { useResponseActionMutations } from "@/hooks/use-response-actions"
import { getApiErrorDetail } from "@/lib/errors"
import { useWorkflowManager } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/** A call a response action makes besides its own run. */
export type ResponseActionCallKind = "revert" | "check"

type TargetKind = "none" | ResponseActionKind

const TARGET_KINDS: readonly TargetKind[] = [
  "none",
  "workflow",
  "action",
  "agent",
]

function isTargetKind(value: string): value is TargetKind {
  return TARGET_KINDS.some((kind) => kind === value)
}

const COPY: Record<
  ResponseActionCallKind,
  {
    title: string
    description: string
    placeholder: string
    promptPlaceholder: string
    saved: string
  }
> = {
  revert: {
    title: "Edit revert",
    description:
      "The workflow, action or agent that undoes a run. Its inputs or prompt read the run's inputs with TRIGGER and its result with RUN.result expressions. A workflow with no inputs reuses the run's inputs.",
    placeholder: "host_id: ${{ RUN.result.host_id }}",
    promptPlaceholder:
      "Release host ${{ TRIGGER.host_id }} from isolation. The run reported: ${{ RUN.result.output }}",
    saved: "Revert saved",
  },
  check: {
    title: "Edit check",
    description:
      "The workflow, action or agent that checks a run before it starts or after it finished, such as looking the target up. Its inputs or prompt read the run's inputs with TRIGGER and a finished run's result with RUN.result expressions, which are empty before the run. A workflow with no inputs gets the run's inputs unchanged.",
    placeholder: "host_id: ${{ TRIGGER.host_id }}",
    promptPlaceholder:
      "Confirm host ${{ TRIGGER.host_id }} exists and is online. Change nothing.",
    saved: "Check saved",
  },
}

function targetKindOf(
  call: ResponseActionCallRead | null | undefined
): TargetKind {
  if (call?.workflow_id) return "workflow"
  if (call?.action_name) return "action"
  if (call?.agent) return "agent"
  return "none"
}

const FORM_ID = "response-action-call-form"

/** Props for {@link ResponseActionCallDialog}. */
export interface ResponseActionCallDialogProps {
  /** The response action being edited. */
  responseAction: ResponseActionRead
  /** Which of its calls to edit. */
  kind: ResponseActionCallKind
  onClose: () => void
}

/** Edit the workflow, action or agent that reverts or checks a response action's run. */
export function ResponseActionCallDialog({
  responseAction,
  kind,
  onClose,
}: ResponseActionCallDialogProps) {
  const workspaceId = useWorkspaceId()
  const copy = COPY[kind]
  const saved = responseAction[kind]
  const { updateResponseActionCall } = useResponseActionMutations(workspaceId)
  const { workflows } = useWorkflowManager()
  const [targetKind, setTargetKind] = useState<TargetKind>(() =>
    targetKindOf(saved)
  )
  const [workflowId, setWorkflowId] = useState(saved?.workflow_id ?? "")
  const [actionName, setActionName] = useState(saved?.action_name ?? "")
  const [agent, setAgent] = useState<ResponseActionAgentValue>({
    agent: saved?.agent ?? "",
    prompt: saved?.prompt ?? "",
  })
  const [source, setSource] = useState(() =>
    saved?.args && Object.keys(saved.args).length > 0
      ? stringify(saved.args)
      : ""
  )
  const [error, setError] = useState<string | null>(null)

  function buildCall(): ResponseActionCall | null {
    if (targetKind === "none") return null
    if (targetKind === "agent") return parseResponseActionAgent(agent)
    const args = parseResponseActionInputs(source)
    if (targetKind === "workflow") {
      if (!workflowId) throw new Error("Choose a workflow")
      return { workflow_id: workflowId, args }
    }
    const name = actionName.trim()
    if (!name) throw new Error("Enter an action name")
    return { action_name: name, args }
  }

  function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    let call: ResponseActionCall | null
    try {
      call = buildCall()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Invalid inputs")
      return
    }
    setError(null)
    updateResponseActionCall.mutate(
      { responseActionId: responseAction.id, kind, call },
      {
        onSuccess: () => {
          toast({ title: copy.saved, description: responseAction.title })
          onClose()
        },
        onError: (apiError: ApiError) => {
          toast({
            title: `Failed to save ${kind}`,
            description: getApiErrorDetail(apiError) ?? apiError.message,
            variant: "destructive",
          })
        },
      }
    )
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>{copy.title}</DialogTitle>
          <DialogDescription>{copy.description}</DialogDescription>
        </DialogHeader>
        <DialogBody>
          <form
            id={FORM_ID}
            className="space-y-4"
            onSubmit={handleSave}
            onKeyDown={submitOnModEnter}
          >
            <div className="space-y-2">
              <Label htmlFor="response-action-call-kind" className="text-xs">
                Runs
              </Label>
              <Select
                value={targetKind}
                onValueChange={(value) => {
                  if (isTargetKind(value)) {
                    setTargetKind(value)
                  }
                }}
              >
                <SelectTrigger
                  id="response-action-call-kind"
                  className="text-xs"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">Nothing</SelectItem>
                  <SelectItem value="workflow">Workflow</SelectItem>
                  <SelectItem value="action">Action</SelectItem>
                  <SelectItem value="agent">Agent</SelectItem>
                </SelectContent>
              </Select>
            </div>
            {targetKind === "workflow" ? (
              <div className="space-y-2">
                <Label
                  htmlFor="response-action-call-workflow"
                  className="text-xs"
                >
                  Workflow
                </Label>
                <Select value={workflowId} onValueChange={setWorkflowId}>
                  <SelectTrigger
                    id="response-action-call-workflow"
                    className="text-xs"
                  >
                    <SelectValue placeholder="Choose a workflow" />
                  </SelectTrigger>
                  <SelectContent>
                    {saved?.workflow_id &&
                    !workflows?.some(
                      (workflow) => workflow.id === saved.workflow_id
                    ) ? (
                      <SelectItem value={saved.workflow_id}>
                        {saved.workflow_title ?? saved.workflow_id}
                      </SelectItem>
                    ) : null}
                    {workflows?.map((workflow) => (
                      <SelectItem key={workflow.id} value={workflow.id}>
                        {workflow.title}
                        {workflow.alias ? (
                          <span className="ml-2 text-muted-foreground">
                            {workflow.alias}
                          </span>
                        ) : null}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            ) : null}
            {targetKind === "action" ? (
              <div className="space-y-2">
                <Label
                  htmlFor="response-action-call-action"
                  className="text-xs"
                >
                  Action name
                </Label>
                <Input
                  id="response-action-call-action"
                  className="text-xs"
                  value={actionName}
                  onChange={(event) => {
                    setActionName(event.target.value)
                    setError(null)
                  }}
                  placeholder="core.http_request"
                />
              </div>
            ) : null}
            {targetKind === "agent" ? (
              <ResponseActionAgentFields
                value={agent}
                onChange={(next) => {
                  setAgent(next)
                  setError(null)
                }}
                savedAgentName={saved?.agent_name}
                placeholder={copy.promptPlaceholder}
                idPrefix="response-action-call"
              />
            ) : null}
            {targetKind === "workflow" || targetKind === "action" ? (
              <div className="space-y-2">
                <Label className="text-xs">Inputs</Label>
                <CodeEditor
                  value={source}
                  onChange={(next) => {
                    setSource(next)
                    setError(null)
                  }}
                  language="yaml"
                  placeholder={copy.placeholder}
                  className="[&_.cm-editor]:min-h-[220px]"
                />
              </div>
            ) : null}
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </form>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={FORM_ID}
            disabled={updateResponseActionCall.isPending}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
