"use client"

import { useState } from "react"
import type { ApiError, ResponseActionRead } from "@/client"
import { CustomIcon } from "@/components/custom-icon"
import {
  CustomIconPicker,
  customIconDraft,
  resolveCustomIconDraft,
} from "@/components/form/custom-icon-picker"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogFooter,
} from "@/components/ui/dialog"
import { toast } from "@/components/ui/use-toast"
import { useResponseActionMutations } from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Props for {@link ResponseActionIconDialog}. */
export interface ResponseActionIconDialogProps {
  /** The workflow response action whose icon is edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Pick a workflow response action's icon: a lucide icon with a color, or a logo. */
export function ResponseActionIconDialog({
  responseAction,
  onClose,
}: ResponseActionIconDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionIcon } = useResponseActionMutations(workspaceId)
  const [draft, setDraft] = useState(() =>
    customIconDraft(responseAction.icon, responseAction.icon_color)
  )
  const { icon, iconColor, invalid } = resolveCustomIconDraft(draft)

  function handleSave() {
    updateResponseActionIcon.mutate(
      {
        responseActionId: responseAction.id,
        icon,
        iconColor,
      },
      {
        onSuccess: () => {
          toast({ title: "Icon saved", description: responseAction.title })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save icon",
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
      <DialogContent size="md" title={`Edit icon of ${responseAction.title}`}>
        <DialogBody>
          <div className="space-y-4">
            <div className="flex items-center gap-3 pr-8">
              <span className="flex size-9 shrink-0 items-center justify-center rounded border">
                <CustomIcon
                  icon={icon}
                  iconColor={iconColor}
                  className="size-5"
                />
              </span>
              <div className="flex min-w-0 flex-1 flex-col">
                <span className="truncate text-xs font-medium">
                  {responseAction.title}
                </span>
                <span className="text-[11px] text-muted-foreground">
                  {icon ? "Custom icon" : "No icon"}
                </span>
              </div>
              <Button
                size="sm"
                variant="outline"
                disabled={!icon}
                onClick={() => setDraft({ ...draft, icon: null })}
              >
                Remove icon
              </Button>
            </div>
            <CustomIconPicker draft={draft} onDraftChange={setDraft} />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            disabled={updateResponseActionIcon.isPending || invalid}
            onClick={handleSave}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
