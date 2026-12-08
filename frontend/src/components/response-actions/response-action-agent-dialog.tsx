"use client"

import { type FormEvent, useState } from "react"
import type { ApiError, ResponseActionRead } from "@/client"
import {
  parseResponseActionAgent,
  ResponseActionAgentFields,
  type ResponseActionAgentValue,
  RUN_PROMPT_PLACEHOLDER,
  submitOnModEnter,
} from "@/components/response-actions/response-action-agent-fields"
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
import { useResponseActionMutations } from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const FORM_ID = "response-action-agent-form"

/** Props for {@link ResponseActionAgentDialog}. */
export interface ResponseActionAgentDialogProps {
  /** The response action being edited. It runs an agent. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Edit the agent a response action runs and the prompt it is given. */
export function ResponseActionAgentDialog({
  responseAction,
  onClose,
}: ResponseActionAgentDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionAgent } = useResponseActionMutations(workspaceId)
  const [value, setValue] = useState<ResponseActionAgentValue>({
    agent: responseAction.agent ?? "",
    prompt: responseAction.prompt ?? "",
  })
  const [error, setError] = useState<string | null>(null)

  function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    let parsed: ResponseActionAgentValue
    try {
      parsed = parseResponseActionAgent(value)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Invalid agent")
      return
    }
    setError(null)
    updateResponseActionAgent.mutate(
      { responseActionId: responseAction.id, ...parsed },
      {
        onSuccess: () => {
          toast({ title: "Agent saved", description: responseAction.title })
          onClose()
        },
        onError: (apiError: ApiError) => {
          const detail = (apiError.body as { detail?: unknown } | undefined)
            ?.detail
          toast({
            title: "Failed to save agent",
            description: typeof detail === "string" ? detail : apiError.message,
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
          <DialogTitle>Edit agent</DialogTitle>
          <DialogDescription>
            {responseAction.title} starts a session of this agent with the
            prompt. Read the case, task, or comment it runs from with TRIGGER
            expressions.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <form
            id={FORM_ID}
            className="space-y-4"
            onSubmit={handleSave}
            onKeyDown={submitOnModEnter}
          >
            <ResponseActionAgentFields
              value={value}
              onChange={(next) => {
                setValue(next)
                setError(null)
              }}
              savedAgentName={responseAction.agent_name}
              placeholder={RUN_PROMPT_PLACEHOLDER}
              idPrefix="response-action-agent"
            />
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </form>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={FORM_ID}
            disabled={updateResponseActionAgent.isPending}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
