"use client"

import { Loader2, Sparkles } from "lucide-react"
import { useEffect, useRef } from "react"
import {
  agentSessionsCreateRetitleJob,
  agentSessionsGetCurrentRetitleJob,
  type RetitleJobRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const RETITLE_POLL_INTERVAL_MS = 1500

function getErrorDetail(error: unknown): string {
  if (error && typeof error === "object" && "body" in error) {
    const body = (error as { body?: { detail?: unknown } }).body
    if (typeof body?.detail === "string" && body.detail.trim().length > 0) {
      return body.detail
    }
  }
  if (error instanceof Error && error.message.trim().length > 0) {
    return error.message
  }
  return "Failed to start chat rename job."
}

function getRunningLabel(status: RetitleJobRead): string {
  const total = status.total ?? 0
  const renamed = status.renamed ?? 0
  if (total === 0) {
    return "Scanning chats..."
  }
  return `${renamed} / ${total} renamed`
}

function getRunningTooltip(status: RetitleJobRead): string {
  const total = status.total ?? 0
  const processed = status.processed ?? 0
  const renamed = status.renamed ?? 0
  const skipped = status.skipped ?? 0
  const failed = status.failed ?? 0
  if (total === 0) {
    return "Scanning workspace chats for default or short titles"
  }
  const parts = [`${processed} of ${total} processed`, `${renamed} renamed`]
  if (skipped > 0) {
    parts.push(`${skipped} skipped`)
  }
  if (failed > 0) {
    parts.push(`${failed} failed`)
  }
  return parts.join(" · ")
}

function getCompletionDescription(status: RetitleJobRead): string {
  const total = status.total ?? 0
  const renamed = status.renamed ?? 0
  const skipped = status.skipped ?? 0
  const failed = status.failed ?? 0

  if (total === 0) {
    return "No chats needed renaming."
  }
  const parts = [`Renamed ${renamed} of ${total} chats`]
  if (skipped > 0) {
    parts.push(`${skipped} skipped`)
  }
  if (failed > 0) {
    parts.push(`${failed} failed`)
  }
  return `${parts.join(", ")}.`
}

/**
 * Controls header action that triggers a background job to regenerate broken
 * chat titles and shows live K / N progress while running.
 */
export function RetitleBrokenChatsButton() {
  const workspaceId = useWorkspaceId()
  const queryClient = useQueryClient()
  const hasWorkspaceUpdate = useScopeCheck("workspace:update")
  const hasAgentExecute = useScopeCheck("agent:execute")
  const canRetitleChats = hasWorkspaceUpdate && hasAgentExecute
  const wasRunningRef = useRef(false)
  const lastRenamedRef = useRef(0)

  const queryKey = ["retitle-jobs", "current", workspaceId] as const

  const statusQuery = useQuery({
    queryKey,
    queryFn: () => agentSessionsGetCurrentRetitleJob({ workspaceId }),
    enabled: Boolean(workspaceId) && canRetitleChats,
    refetchInterval: (query) =>
      query.state.data?.status === "running" ? RETITLE_POLL_INTERVAL_MS : false,
    refetchOnWindowFocus: false,
  })

  const startMutation = useMutation({
    mutationFn: () => agentSessionsCreateRetitleJob({ workspaceId }),
    onSuccess: (data) => {
      queryClient.setQueryData(queryKey, data)
      if (data.status === "running") {
        wasRunningRef.current = true
        lastRenamedRef.current = data.renamed ?? 0
      } else if (data.status === "completed") {
        void queryClient.invalidateQueries({ queryKey: ["chats", workspaceId] })
        void queryClient.invalidateQueries({
          queryKey: ["agent-sessions", workspaceId],
        })
        toast({
          title:
            (data.total ?? 0) === 0
              ? "All chat titles look good"
              : "Chat titles updated",
          description: getCompletionDescription(data),
        })
      }
    },
    onError: (error) => {
      toast({
        variant: "destructive",
        title: "Could not rename chats",
        description: getErrorDetail(error),
      })
    },
  })

  const jobStatus = statusQuery.data

  useEffect(() => {
    if (!jobStatus || !workspaceId) {
      return
    }

    if (jobStatus.status === "running") {
      wasRunningRef.current = true
      const currentRenamed = jobStatus.renamed ?? 0
      if (currentRenamed > lastRenamedRef.current) {
        lastRenamedRef.current = currentRenamed
        void queryClient.invalidateQueries({ queryKey: ["chats", workspaceId] })
        void queryClient.invalidateQueries({
          queryKey: ["agent-sessions", workspaceId],
        })
      }
      return
    }

    if (!wasRunningRef.current) {
      return
    }

    wasRunningRef.current = false
    lastRenamedRef.current = 0
    void queryClient.invalidateQueries({ queryKey: ["chats", workspaceId] })
    void queryClient.invalidateQueries({
      queryKey: ["agent-sessions", workspaceId],
    })

    if (jobStatus.status === "completed") {
      toast({
        title:
          (jobStatus.total ?? 0) === 0
            ? "All chat titles look good"
            : "Chat titles updated",
        description: getCompletionDescription(jobStatus),
      })
    } else if (jobStatus.status === "failed") {
      toast({
        variant: "destructive",
        title: "Could not rename chats",
        description: "The background rename job stopped before completing.",
      })
    }
  }, [jobStatus, queryClient, workspaceId])

  if (!canRetitleChats) {
    return null
  }

  const isRunning = jobStatus?.status === "running"
  const isBusy = isRunning || startMutation.isPending

  let label = "Rename chats"
  let tooltipText =
    "Regenerate titles for chats with default or short names in the background"
  if (isRunning && jobStatus) {
    label = getRunningLabel(jobStatus)
    tooltipText = getRunningTooltip(jobStatus)
  } else if (startMutation.isPending) {
    label = "Starting..."
  }

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-7 gap-1.5 px-2.5 text-xs font-normal"
          disabled={isBusy}
          aria-busy={isBusy}
          onClick={() => startMutation.mutate()}
        >
          {isBusy ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
          ) : (
            <Sparkles className="h-3.5 w-3.5 text-muted-foreground" />
          )}
          <span className="tabular-nums">{label}</span>
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom" align="end">
        {tooltipText}
      </TooltipContent>
    </Tooltip>
  )
}
