"use client"

import { AlertTriangleIcon, Loader2Icon } from "lucide-react"
import {
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  useEffect,
  useRef,
  useState,
} from "react"
import { type SyncOperationRead, workflowsListSyncOperations } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { GitSyncNotice } from "@/components/workspace-sync/git-sync-change-list"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { sendSyncOperationCommand } from "@/lib/workspace-sync-command"
import {
  expireSyncOperation,
  observeSyncHistory,
  observeSyncOperation,
} from "@/lib/workspace-sync-operations"

/**
 * Observe recent operations so background completions refresh workspace data.
 */
export function useSyncOperationHistory(
  workspaceId: string
): SyncOperationRead | undefined {
  const client = useQueryClient()
  const { data } = useQuery({
    queryKey: ["sync-operations", workspaceId, undefined],
    queryFn: () => workflowsListSyncOperations({ workspaceId, limit: 10 }),
  })
  useEffect(() => {
    if (!data) return
    observeSyncHistory(client, workspaceId, data.items, true)
  }, [client, workspaceId, data])

  const latest = data?.items[0]
  return latest ? expireSyncOperation(latest) : undefined
}

/**
 * Compact status chip for a retryable failure or an operation in progress.
 */
export function SyncOperationIndicator({
  workspaceId,
}: {
  workspaceId: string
}) {
  const { data } = useQuery({
    queryKey: ["sync-operations", workspaceId, undefined],
    queryFn: () => workflowsListSyncOperations({ workspaceId, limit: 10 }),
  })
  const latest = data?.items[0]
  if (!latest) return null
  const operation = expireSyncOperation(latest)
  if (operation.status === "applying") {
    return <ApplyingOperationIndicator operation={operation} />
  }
  if (operation.status === "failed" && operation.can_retry) {
    return (
      <FailedOperationIndicator
        key={operation.id}
        workspaceId={workspaceId}
        operation={operation}
      />
    )
  }
  return null
}

/**
 * Notice retained for the unconnected Git sync view.
 */
export function SyncOperationStatus({ workspaceId }: { workspaceId: string }) {
  const operation = useSyncOperationHistory(workspaceId)
  if (!operation) return null
  if (operation.status === "applying") {
    return (
      <GitSyncNotice
        tone="info"
        icon={<Loader2Icon className="mt-px size-3.5 shrink-0 animate-spin" />}
      >
        {getApplyingMessage(operation)}
      </GitSyncNotice>
    )
  }
  if (operation.status === "failed" && operation.can_retry) {
    return (
      <RetryNotice
        key={operation.id}
        workspaceId={workspaceId}
        operation={operation}
      />
    )
  }
  return null
}

function ApplyingOperationIndicator({
  operation,
}: {
  operation: SyncOperationRead
}) {
  const {
    open,
    onOpenChange,
    hoverOpenedRef,
    hoverProps,
    contentProps,
    triggerProps,
  } = useHoverPopover()
  const label = operation.direction === "push" ? "Pushing…" : "Pulling…"
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          className="h-7 gap-1.5 px-2 text-xs text-muted-foreground"
          {...triggerProps}
          {...hoverProps}
        >
          <Loader2Icon className="size-3.5 animate-spin" />
          {label}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        portal
        side="top"
        align="end"
        avoidCollisions={false}
        className="w-72 max-h-[var(--radix-popover-content-available-height)] overflow-y-auto p-3 text-xs shadow-none"
        {...contentProps}
        onOpenAutoFocus={(event) => {
          if (hoverOpenedRef.current) event.preventDefault()
        }}
        onCloseAutoFocus={(event) => {
          if (hoverOpenedRef.current) event.preventDefault()
        }}
      >
        {getApplyingMessage(operation)}
      </PopoverContent>
    </Popover>
  )
}

function FailedOperationIndicator({
  workspaceId,
  operation,
}: {
  workspaceId: string
  operation: SyncOperationRead
}) {
  const {
    open,
    onOpenChange,
    hoverOpenedRef,
    hoverProps,
    contentProps,
    triggerProps,
  } = useHoverPopover()
  const retry = useSyncOperationRetry(workspaceId, operation)
  const direction = operation.direction === "push" ? "push" : "pull"
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          className="h-7 gap-1.5 px-2 text-xs text-rose-500 hover:text-rose-600"
          {...triggerProps}
          {...hoverProps}
        >
          <AlertTriangleIcon className="size-3.5 fill-red-500 stroke-white" />
          {direction === "push" ? "Push failed" : "Pull failed"}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        portal
        side="top"
        align="end"
        avoidCollisions={false}
        className="w-80 max-h-[var(--radix-popover-content-available-height)] overflow-y-auto border-rose-300 bg-rose-50 p-3 text-xs text-rose-600 shadow-none dark:border-rose-900 dark:bg-rose-950 dark:text-rose-300"
        {...contentProps}
        onOpenAutoFocus={(event) => {
          if (hoverOpenedRef.current) event.preventDefault()
        }}
        onCloseAutoFocus={(event) => {
          if (hoverOpenedRef.current) event.preventDefault()
        }}
      >
        <div className="flex flex-col gap-3">
          <div className="flex flex-col gap-1">
            <p className="font-semibold">Last {direction} did not finish</p>
            <p>{operation.error ?? "Retry to resume it."}</p>
            {operation.data_applied && (
              <p>
                Workspace changes were already imported and will not be imported
                again.
              </p>
            )}
            {retry.error && <p>Could not retry. Refresh and try again.</p>}
          </div>
          <div className="flex justify-end">
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-7"
              disabled={retry.isPending}
              onClick={() => retry.mutate()}
            >
              Retry
            </Button>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

function useHoverPopover() {
  const [open, setOpen] = useState(false)
  const openRef = useRef(false)
  const hoverOpenedRef = useRef(false)
  const openTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(
    undefined
  )

  function clearOpenTimer() {
    if (openTimer.current !== undefined) {
      clearTimeout(openTimer.current)
      openTimer.current = undefined
    }
  }

  function clearCloseTimer() {
    if (closeTimer.current !== undefined) {
      clearTimeout(closeTimer.current)
      closeTimer.current = undefined
    }
  }

  useEffect(
    () => () => {
      clearOpenTimer()
      clearCloseTimer()
    },
    []
  )

  function onOpenChange(nextOpen: boolean) {
    clearOpenTimer()
    clearCloseTimer()
    openRef.current = nextOpen
    if (nextOpen) hoverOpenedRef.current = false
    setOpen(nextOpen)
  }

  const triggerProps = {
    onClick: (event: ReactMouseEvent<HTMLButtonElement>) => {
      if (!openRef.current || !hoverOpenedRef.current) return
      event.preventDefault()
      clearOpenTimer()
      clearCloseTimer()
      hoverOpenedRef.current = false
    },
  }

  const hoverProps = {
    onPointerEnter: (event: ReactPointerEvent) => {
      if (event.pointerType !== "mouse") return
      clearCloseTimer()
      if (openRef.current) return
      clearOpenTimer()
      openTimer.current = setTimeout(() => {
        openTimer.current = undefined
        if (openRef.current) return
        hoverOpenedRef.current = true
        openRef.current = true
        setOpen(true)
      }, 100)
    },
    onPointerLeave: (event: ReactPointerEvent) => {
      if (event.pointerType !== "mouse") return
      clearOpenTimer()
      clearCloseTimer()
      if (!openRef.current || !hoverOpenedRef.current) return
      closeTimer.current = setTimeout(() => {
        closeTimer.current = undefined
        if (!openRef.current || !hoverOpenedRef.current) return
        openRef.current = false
        setOpen(false)
      }, 150)
    },
  }

  const contentProps = {
    ...hoverProps,
    onPointerDown: () => {
      clearCloseTimer()
      hoverOpenedRef.current = false
    },
  }

  return {
    open,
    onOpenChange,
    hoverOpenedRef,
    hoverProps,
    contentProps,
    triggerProps,
  }
}

function RetryNotice({
  workspaceId,
  operation,
}: {
  workspaceId: string
  operation: SyncOperationRead
}) {
  const retry = useSyncOperationRetry(workspaceId, operation)
  const direction = operation.direction === "push" ? "push" : "pull"
  return (
    <GitSyncNotice tone="error">
      <span className="flex items-center gap-3">
        <span className="min-w-0 flex-1">
          Last {direction} did not finish.{" "}
          {operation.error ?? "Retry to resume it."}
          {operation.data_applied &&
            " Workspace changes were already imported and will not be imported again."}
          {retry.error && " Could not retry. Refresh and try again."}
        </span>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-7 shrink-0"
          disabled={retry.isPending}
          onClick={() => retry.mutate()}
        >
          Retry
        </Button>
      </span>
    </GitSyncNotice>
  )
}

function useSyncOperationRetry(
  workspaceId: string,
  operation: SyncOperationRead
) {
  const client = useQueryClient()
  const retry = useMutation({
    mutationFn: () => sendSyncOperationCommand(workspaceId, operation, "retry"),
    onSuccess: (updated) => {
      observeSyncOperation(client, workspaceId, updated)
      void client.invalidateQueries({
        queryKey: ["sync-operations", workspaceId],
      })
    },
    onError: () => {
      void client.invalidateQueries({
        queryKey: ["sync-operations", workspaceId],
      })
    },
  })
  return retry
}

function getApplyingMessage(operation: SyncOperationRead): string {
  if (operation.direction === "push") {
    const branch = operation.inputs.push?.branch
    return `Pushing${branch ? ` to ${branch}` : ""} in the background. You can leave this page.`
  }
  if (operation.data_applied) {
    return "Pull imported. Finishing schedules and background work."
  }
  return "Pulling into the workspace in the background. You can leave this page."
}
