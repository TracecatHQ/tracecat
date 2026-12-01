"use client"

import { useState } from "react"
import { parse, stringify } from "yaml"
import type { ApiError, TaskActionRead } from "@/client"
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
import { useTaskActionMutations } from "@/hooks/use-task-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const PLACEHOLDER = "value: ${{ TRIGGER.case_id }}"

/**
 * Parse the editor's YAML into action inputs.
 *
 * Returns `null` for an empty document, and throws when the document is not a
 * mapping.
 */
export function parseTaskActionInputs(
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
    throw new Error("Action inputs must be a mapping of input names to values")
  }
  return parsed as Record<string, unknown>
}

/** Props for {@link TaskActionInputsDialog}. */
export interface TaskActionInputsDialogProps {
  /** The action task action being edited. */
  taskAction: TaskActionRead
  onClose: () => void
}

/** Edit the Action inputs an action task action runs with. */
export function TaskActionInputsDialog({
  taskAction,
  onClose,
}: TaskActionInputsDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateTaskActionArgs } = useTaskActionMutations(workspaceId)
  const [source, setSource] = useState(() =>
    taskAction.args && Object.keys(taskAction.args).length > 0
      ? stringify(taskAction.args)
      : ""
  )
  const [parseError, setParseError] = useState<string | null>(null)

  function handleSave() {
    let args: Record<string, unknown> | null
    try {
      args = parseTaskActionInputs(source)
    } catch (error) {
      setParseError(error instanceof Error ? error.message : "Invalid YAML")
      return
    }
    setParseError(null)
    updateTaskActionArgs.mutate(
      { taskActionId: taskAction.id, args },
      {
        onSuccess: () => {
          toast({ title: "Action inputs saved", description: taskAction.title })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save action inputs",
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
          <DialogTitle>Edit action inputs</DialogTitle>
          <DialogDescription>
            {taskAction.title} runs with these inputs. Read the case, task, or
            comment it runs from with TRIGGER expressions.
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
            disabled={updateTaskActionArgs.isPending}
            onClick={handleSave}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
