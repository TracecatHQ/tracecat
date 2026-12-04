"use client"

import { type FormEvent, useState } from "react"
import type { ApiError, ResponseActionRead } from "@/client"
import { DefendTechniquePicker } from "@/components/response-actions/defend-techniques"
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
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import {
  useDefendCatalog,
  useResponseActionMutations,
} from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const FORM_ID = "response-action-details-form"

/** Props for {@link ResponseActionDetailsDialog}. */
export interface ResponseActionDetailsDialogProps {
  /** The response action being edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Edit the title, description and D3FEND techniques of a response action. */
export function ResponseActionDetailsDialog({
  responseAction,
  onClose,
}: ResponseActionDetailsDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionDetails } =
    useResponseActionMutations(workspaceId)
  const [title, setTitle] = useState(responseAction.title)
  const [description, setDescription] = useState(
    responseAction.description ?? ""
  )
  const savedTechniques = responseAction.classification?.defend ?? []
  const [defendTechniques, setDefendTechniques] = useState(() =>
    savedTechniques.map((technique) => technique.id)
  )
  const { catalog } = useDefendCatalog(workspaceId)
  const target =
    responseAction.kind === "workflow" ? "workflow" : "registry action"

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    updateResponseActionDetails.mutate(
      {
        responseActionId: responseAction.id,
        title: title.trim() || null,
        description: description.trim() || null,
        defendTechniques,
      },
      {
        onSuccess: () => {
          toast({ title: "Response action saved" })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save response action",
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
          <DialogTitle>Edit details</DialogTitle>
          <DialogDescription>
            Leave a field empty to use the {target}'s own title or description.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <form id={FORM_ID} className="space-y-4" onSubmit={handleSubmit}>
            <div className="space-y-2">
              <Label htmlFor="response-action-title" className="text-xs">
                Title
              </Label>
              <Input
                id="response-action-title"
                value={title}
                maxLength={255}
                onChange={(event) => setTitle(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="response-action-description" className="text-xs">
                Description
              </Label>
              <Textarea
                id="response-action-description"
                value={description}
                maxLength={2000}
                rows={4}
                onChange={(event) => setDescription(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label className="text-xs">D3FEND techniques</Label>
              <p className="text-xs text-muted-foreground">
                MITRE D3FEND countermeasures this response action carries out.
              </p>
              <DefendTechniquePicker
                value={defendTechniques}
                onChange={setDefendTechniques}
                techniques={catalog?.techniques ?? []}
                saved={savedTechniques}
              />
            </div>
          </form>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={FORM_ID}
            disabled={updateResponseActionDetails.isPending}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
