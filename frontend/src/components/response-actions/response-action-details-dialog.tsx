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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import {
  useAllResponseActions,
  useDefendCatalog,
  useResponseActionMutations,
} from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const NO_REVERT_ACTION = "__none__"
const FORM_ID = "response-action-details-form"
const REF_PATTERN = /^[a-z][a-z0-9_]{0,63}$/
/** 32 hex digits read as a response action ID, so they cannot be a ref. */
const UUID_LIKE_PATTERN = /^[0-9a-f]{32}$/

function errorMessage(error: ApiError): string {
  const body = error.body as { detail?: unknown } | undefined
  const detail = body?.detail
  if (typeof detail === "string") {
    return detail
  }
  if (typeof detail === "object" && detail !== null && "message" in detail) {
    return String(detail.message)
  }
  return error.message
}

/** Props for {@link ResponseActionDetailsDialog}. */
export interface ResponseActionDetailsDialogProps {
  /** The response action being edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Edit the ref, title, description, D3FEND techniques and revert action of a response action. */
export function ResponseActionDetailsDialog({
  responseAction,
  onClose,
}: ResponseActionDetailsDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionDetails } =
    useResponseActionMutations(workspaceId)
  const [ref, setRef] = useState(responseAction.ref)
  const [refError, setRefError] = useState<string | null>(null)
  const [title, setTitle] = useState(responseAction.title)
  const [description, setDescription] = useState(
    responseAction.description ?? ""
  )
  const savedTechniques = responseAction.classification?.defend ?? []
  const [defendTechniques, setDefendTechniques] = useState(() =>
    savedTechniques.map((technique) => technique.id)
  )
  const { catalog } = useDefendCatalog(workspaceId)
  const [revertAction, setRevertAction] = useState(
    responseAction.revert_action ?? NO_REVERT_ACTION
  )
  const { responseActions } = useAllResponseActions(workspaceId)
  const revertOptions = responseActions.filter(
    (candidate) => candidate.id !== responseAction.id
  )
  const target =
    responseAction.kind === "workflow" ? "workflow" : "registry action"

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!REF_PATTERN.test(ref)) {
      setRefError(
        "Use lowercase letters, digits and underscores, starting with a letter."
      )
      return
    }
    if (UUID_LIKE_PATTERN.test(ref)) {
      setRefError("A reference cannot be 32 hex digits, which read as an ID.")
      return
    }
    updateResponseActionDetails.mutate(
      {
        responseActionId: responseAction.id,
        ref: ref === responseAction.ref ? undefined : ref,
        title: title.trim() || null,
        description: description.trim() || null,
        defendTechniques,
        revertAction: revertAction === NO_REVERT_ACTION ? null : revertAction,
      },
      {
        onSuccess: () => {
          toast({ title: "Response action saved" })
          onClose()
        },
        onError: (error: ApiError) => {
          if (error.status === 409) {
            setRefError(errorMessage(error))
            return
          }
          toast({
            title: "Failed to save response action",
            description: errorMessage(error),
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
              <Label htmlFor="response-action-ref" className="text-xs">
                Reference
              </Label>
              <Input
                id="response-action-ref"
                value={ref}
                maxLength={64}
                className="font-mono text-xs"
                aria-invalid={refError !== null}
                aria-describedby="response-action-ref-help"
                onChange={(event) => {
                  setRef(event.target.value)
                  setRefError(null)
                }}
              />
              <p
                id="response-action-ref-help"
                className={
                  refError
                    ? "text-xs text-destructive"
                    : "text-xs text-muted-foreground"
                }
              >
                {refError ??
                  "Case types, Git sync and the API name the response action by its reference. It cannot change while a case type or case task uses it."}
              </p>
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
            <div className="space-y-2">
              <Label htmlFor="response-action-revert" className="text-xs">
                Revert action
              </Label>
              <p className="text-xs text-muted-foreground">
                The response action that undoes this one, such as releasing a
                host that this one isolates.
              </p>
              <Select value={revertAction} onValueChange={setRevertAction}>
                <SelectTrigger id="response-action-revert" className="text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NO_REVERT_ACTION}>None</SelectItem>
                  {responseAction.revert_action &&
                  !revertOptions.some(
                    (option) => option.ref === responseAction.revert_action
                  ) ? (
                    <SelectItem value={responseAction.revert_action}>
                      {responseAction.revert_action}
                    </SelectItem>
                  ) : null}
                  {revertOptions.map((option) => (
                    <SelectItem key={option.id} value={option.ref}>
                      {option.title}
                      <span className="ml-2 text-muted-foreground">
                        {option.ref}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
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
