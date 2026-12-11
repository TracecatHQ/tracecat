"use client"

import { ChevronLeftIcon, ChevronRightIcon, RadioIcon } from "lucide-react"
import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { EventSourcePanel } from "@/components/triggers/object-storage/event-source-panel"
import { describeEventSource } from "@/components/triggers/object-storage/event-source-providers"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import {
  ProvisioningStatusLabel,
  SubscriptionStatusLabel,
  TriggerStatusLabel,
} from "@/components/triggers/trigger-status"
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
import { useEventSources } from "@/hooks/use-triggers"
import { useTriggerKindAccess } from "@/hooks/use-triggers-access"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Header button that opens the workspace's event sources dialog.
 * Hidden without `trigger:read` or the `object_triggers` entitlement; mounts
 * the dialog (and its data query) only while open.
 */
export function EventSourcesButton() {
  const canRead = useScopeCheck("trigger:read")
  const kindAccess = useTriggerKindAccess()
  const [open, setOpen] = useState(false)

  if (canRead !== true || kindAccess("object_triggers") !== "enabled") {
    return null
  }

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 bg-background"
        onClick={() => setOpen(true)}
      >
        <RadioIcon className="mr-1 h-3.5 w-3.5" />
        Event sources
      </Button>
      {open ? <EventSourcesDialog open={open} onOpenChange={setOpen} /> : null}
    </>
  )
}

/**
 * Lists every event source in the workspace—including unbound sources with no
 * triggers attached—and opens `EventSourcePanel` to inspect, toggle, or delete
 * one.
 */
export function EventSourcesDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const workspaceId = useWorkspaceId()
  const { sources, isLoading, error } = useEventSources(workspaceId, {
    enabled: open,
  })
  const [selectedSourceId, setSelectedSourceId] = useState<string | null>(null)

  const selected = selectedSourceId
    ? (sources.find((source) => source.id === selectedSourceId) ?? null)
    : null

  let content: React.ReactNode
  if (selectedSourceId) {
    content = (
      <EventSourcePanel
        workspaceId={workspaceId}
        sourceId={selectedSourceId}
        onDeleted={() => setSelectedSourceId(null)}
      />
    )
  } else if (isLoading) {
    content = <CenteredSpinner />
  } else if (error) {
    content = (
      <p className="text-xs text-destructive">
        Couldn't load event sources. {describeTriggerError(error)}
      </p>
    )
  } else if (sources.length === 0) {
    content = (
      <p className="rounded-md border border-dashed px-4 py-6 text-center text-xs text-muted-foreground">
        No event sources yet. Create an object storage trigger to add one.
      </p>
    )
  } else {
    content = (
      <div className="space-y-2">
        {sources.map((source) => {
          const provisioningStatus = source.provisioning_status ?? "ready"
          return (
            <button
              key={source.id}
              type="button"
              className="flex w-full items-center gap-3 rounded-md border px-3 py-3 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
              onClick={() => setSelectedSourceId(source.id)}
            >
              <div className="min-w-0 flex-1 space-y-1">
                <p className="truncate text-sm font-medium">{source.name}</p>
                <p className="truncate font-mono text-xs text-muted-foreground">
                  {describeEventSource(source)}
                </p>
                <div className="flex flex-wrap items-center gap-4 pt-0.5">
                  {provisioningStatus !== "ready" ? (
                    <ProvisioningStatusLabel status={provisioningStatus} />
                  ) : null}
                  <SubscriptionStatusLabel
                    status={source.subscription_status}
                  />
                  <TriggerStatusLabel status={source.status} />
                </div>
              </div>
              <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground" />
            </button>
          )
        })}
      </div>
    )
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>
            {selected ? selected.name : "Event sources"}
          </DialogTitle>
          <DialogDescription>
            {selected
              ? "Manage this inbound feed, its setup steps, or delete it once no triggers use it."
              : "Inbound feeds shared by object storage triggers. Select a source to inspect or delete it."}
          </DialogDescription>
        </DialogHeader>
        <DialogBody>{content}</DialogBody>
        {selectedSourceId ? (
          <DialogFooter className="sm:justify-start">
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => setSelectedSourceId(null)}
            >
              <ChevronLeftIcon className="mr-1 size-3.5" />
              All sources
            </Button>
          </DialogFooter>
        ) : null}
      </DialogContent>
    </Dialog>
  )
}
