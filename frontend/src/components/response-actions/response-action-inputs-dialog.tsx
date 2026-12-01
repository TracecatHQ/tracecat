"use client"

import { useState } from "react"
import { parse, stringify } from "yaml"
import type { ApiError, ResponseActionRead } from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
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

const PLACEHOLDER = "value: ${{ TRIGGER.case_id }}"
const WORKFLOW_PLACEHOLDER = "severity: high"

/**
 * Parse the editor's YAML into action inputs.
 *
 * Returns `null` for an empty document, and throws when the document is not a
 * mapping.
 */
export function parseResponseActionInputs(
  source: string
): Record<string, unknown> | null {
  if (source.trim() === "") {
    return null
  }
  const parsed: unknown = parse(source)
  if (parsed === null || parsed === undefined) {
    return null
  }
  if (typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Inputs must be a mapping of input names to values")
  }
  return parsed as Record<string, unknown>
}

/** Props for {@link ResponseActionInputsDialog}. */
export interface ResponseActionInputsDialogProps {
  /** The response action being edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Edit the inputs a response action runs with: an action's arguments or a workflow's trigger payload. */
export function ResponseActionInputsDialog({
  responseAction,
  onClose,
}: ResponseActionInputsDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionArgs } = useResponseActionMutations(workspaceId)
  const [source, setSource] = useState(() =>
    responseAction.args && Object.keys(responseAction.args).length > 0
      ? stringify(responseAction.args)
      : ""
  )
  const [parseError, setParseError] = useState<string | null>(null)

  function handleSave() {
    let args: Record<string, unknown> | null
    try {
      args = parseResponseActionInputs(source)
    } catch (error) {
      setParseError(error instanceof Error ? error.message : "Invalid YAML")
      return
    }
    setParseError(null)
    updateResponseActionArgs.mutate(
      { responseActionId: responseAction.id, args },
      {
        onSuccess: () => {
          toast({
            title: "Inputs saved",
            description: responseAction.title,
          })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save inputs",
            description: error.message,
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
          <DialogTitle>Edit inputs</DialogTitle>
          <DialogDescription>
            {responseAction.kind === "workflow"
              ? `${responseAction.title} starts with these inputs as its trigger payload.`
              : `${responseAction.title} runs with these inputs. Read the case, task, or comment it runs from with TRIGGER expressions.`}
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="space-y-2">
            <CodeEditor
              value={source}
              onChange={setSource}
              language="yaml"
              placeholder={
                responseAction.kind === "workflow"
                  ? WORKFLOW_PLACEHOLDER
                  : PLACEHOLDER
              }
              className="[&_.cm-editor]:min-h-[220px]"
            />
            {parseError ? (
              <p className="text-xs text-destructive">{parseError}</p>
            ) : null}
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            disabled={updateResponseActionArgs.isPending}
            onClick={handleSave}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
