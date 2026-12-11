"use client"

import { AlertTriangleIcon, Trash2Icon } from "lucide-react"
import { useState } from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { CopyableValue } from "@/components/triggers/object-storage/copyable-value"
import {
  describeEventSource,
  getEventSourceProvider,
} from "@/components/triggers/object-storage/event-source-providers"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import {
  ProvisioningStatusLabel,
  SubscriptionStatusLabel,
  TriggerStatusLabel,
} from "@/components/triggers/trigger-status"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useEventSource, useTriggerMutations } from "@/hooks/use-triggers"

/**
 * An event source: where its provider delivers, whether the feed is
 * confirmed, its setup steps (`EVENT_SOURCE_PROVIDERS`), and deletion.
 */
export function EventSourcePanel({
  workspaceId,
  sourceId,
  keyPrefix,
  onDeleted,
}: {
  workspaceId: string
  sourceId: string
  /** The reading trigger's prefix, for the loop warning. Omit outside a trigger view. */
  keyPrefix?: string
  /** Called after the event source is deleted. */
  onDeleted?: () => void
}) {
  const canUpdate = useScopeCheck("trigger:update")
  const canDelete = useScopeCheck("trigger:delete")
  const [confirmDelete, setConfirmDelete] = useState(false)
  const {
    data: source,
    isLoading,
    error,
  } = useEventSource(workspaceId, sourceId)
  const { updateEventSource, deleteEventSource } =
    useTriggerMutations(workspaceId)

  if (isLoading) {
    return <CenteredSpinner />
  }
  if (error || !source) {
    return (
      <p className="text-xs text-destructive">
        Couldn't load the event source.{" "}
        {error ? describeTriggerError(error) : ""}
      </p>
    )
  }

  const provider = getEventSourceProvider(source.kind)
  const provisioningStatus = source.provisioning_status ?? "ready"
  const isDeleting = provisioningStatus === "deleting"

  async function setOnline(online: boolean) {
    try {
      await updateEventSource.mutateAsync({
        sourceId,
        requestBody: { status: online ? "online" : "offline" },
      })
    } catch (err) {
      toast({
        title: online
          ? "Couldn't put the source online"
          : "Couldn't take the source offline",
        description: describeTriggerError(err),
        variant: "destructive",
      })
    }
  }

  async function handleDelete() {
    try {
      await deleteEventSource.mutateAsync(sourceId)
      toast({ title: "Event source deleted" })
      onDeleted?.()
    } catch (err) {
      toast({
        title: "Couldn't delete the event source",
        description: describeTriggerError(err),
        variant: "destructive",
      })
    } finally {
      setConfirmDelete(false)
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 space-y-1">
          <p className="text-sm font-medium">{source.name}</p>
          <p className="truncate font-mono text-xs text-muted-foreground">
            {describeEventSource(source)}
          </p>
          <div className="flex flex-wrap items-center gap-4 pt-1">
            {provisioningStatus !== "ready" ? (
              <ProvisioningStatusLabel status={provisioningStatus} />
            ) : null}
            <SubscriptionStatusLabel status={source.subscription_status} />
            <TriggerStatusLabel status={source.status} />
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Switch
            aria-label={`${source.name} online`}
            checked={source.status === "online"}
            disabled={
              canUpdate !== true || updateEventSource.isPending || isDeleting
            }
            onCheckedChange={setOnline}
          />
          {canDelete === true ? (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7 text-destructive"
              aria-label={`Delete ${source.name}`}
              disabled={deleteEventSource.isPending || isDeleting}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2Icon className="size-4" />
            </Button>
          ) : null}
        </div>
      </div>

      {source.provisioning_error ? (
        <Alert variant="destructive">
          <AlertTriangleIcon className="size-4" />
          <AlertTitle className="text-xs">Provisioning error</AlertTitle>
          <AlertDescription className="text-xs">
            {source.provisioning_error}
          </AlertDescription>
        </Alert>
      ) : null}

      {provider?.sender === null ? null : (
        <div className="space-y-2">
          <p className="text-xs font-medium">Endpoint URL</p>
          {source.endpoint_url ? (
            <>
              <CopyableValue
                value={source.endpoint_url}
                toastMessage="Endpoint URL copied"
              />
              <p className="text-xs text-muted-foreground">
                Treat it like a secret: the URL is how events reach this source,
                and it doesn't change.
              </p>
            </>
          ) : (
            <p className="text-xs text-muted-foreground">
              Hidden. Only members who can change triggers (trigger:update) can
              see the URL {provider?.sender ?? "the provider"} delivers to.
            </p>
          )}
        </div>
      )}

      {provider ? (
        <provider.Setup workspaceId={workspaceId} source={source} />
      ) : (
        <p className="text-xs text-muted-foreground">
          This version of Tracecat can't show setup steps for {source.kind}{" "}
          sources.
        </p>
      )}

      {keyPrefix !== undefined ? (
        <Alert>
          <AlertTriangleIcon className="size-4" />
          <AlertTitle className="text-xs">Avoid loops</AlertTitle>
          <AlertDescription className="text-xs text-muted-foreground">
            A workflow or agent that writes to this bucket under{" "}
            {keyPrefix ? (
              <code className="font-mono">{keyPrefix}</code>
            ) : (
              "any key"
            )}{" "}
            starts itself again for every object it writes. Write results under
            another prefix or to another bucket.
          </AlertDescription>
        </Alert>
      ) : null}

      <AlertDialog open={confirmDelete} onOpenChange={setConfirmDelete}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {source.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              Queued and stopped events for this source will be discarded. You
              can't delete a source while any trigger uses it—delete or repoint
              those triggers first. {provider?.deleteNote}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={deleteEventSource.isPending}
              onClick={handleDelete}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
