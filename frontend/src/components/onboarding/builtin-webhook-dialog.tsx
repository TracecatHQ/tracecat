"use client"

import type { WebhookRead } from "@/client"
import { WebhookControls } from "@/components/builder/panel/trigger-panel"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"

/** Configure a built-in workflow's webhook without opening the workflow editor. */
export function BuiltinWebhookDialog({
  open,
  onOpenChange,
  workflowTitle,
  workflowId,
  webhook,
  readOnly,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workflowTitle: string
  workflowId: string
  webhook: WebhookRead
  readOnly: boolean
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Webhook</DialogTitle>
          <DialogDescription>{workflowTitle}</DialogDescription>
        </DialogHeader>
        <DialogBody>
          <WebhookControls
            webhook={webhook}
            workflowId={workflowId}
            readOnly={readOnly}
          />
        </DialogBody>
      </DialogContent>
    </Dialog>
  )
}
