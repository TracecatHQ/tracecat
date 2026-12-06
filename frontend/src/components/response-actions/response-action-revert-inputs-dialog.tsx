"use client"

import { useState } from "react"
import { stringify } from "yaml"
import type { ApiError, ResponseActionRead } from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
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
import { toast } from "@/components/ui/use-toast"
import { useResponseActionMutations } from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const PLACEHOLDER = "host_id: ${{ RUN.result.host_id }}"

/** Props for {@link ResponseActionRevertInputsDialog}. */
export interface ResponseActionRevertInputsDialogProps {
  /** The response action being edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Edit the inputs a revert of a response action's run starts with. */
export function ResponseActionRevertInputsDialog({
  responseAction,
  onClose,
}: ResponseActionRevertInputsDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionRevertArgs } =
    useResponseActionMutations(workspaceId)
  const [source, setSource] = useState(() =>
    responseAction.revert_args &&
    Object.keys(responseAction.revert_args).length > 0
      ? stringify(responseAction.revert_args)
      : ""
  )
  const [parseError, setParseError] = useState<string | null>(null)

  function handleSave() {
    let revertArgs: Record<string, unknown> | null
    try {
      revertArgs = parseResponseActionInputs(source)
    } catch (error) {
      setParseError(error instanceof Error ? error.message : "Invalid YAML")
      return
    }
    setParseError(null)
    updateResponseActionRevertArgs.mutate(
      { responseActionId: responseAction.id, revertArgs },
      {
        onSuccess: () => {
          toast({
            title: "Revert inputs saved",
            description: responseAction.title,
          })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save revert inputs",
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
          <DialogTitle>Edit revert inputs</DialogTitle>
          <DialogDescription>
            Reverting a run of {responseAction.title} starts{" "}
            {responseAction.revert_action} with these inputs. Read the run with
            RUN.inputs and RUN.result expressions. Leave empty to reuse the
            run&apos;s inputs.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="space-y-2">
            <CodeEditor
              value={source}
              onChange={setSource}
              language="yaml"
              placeholder={PLACEHOLDER}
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
            disabled={updateResponseActionRevertArgs.isPending}
            onClick={handleSave}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
