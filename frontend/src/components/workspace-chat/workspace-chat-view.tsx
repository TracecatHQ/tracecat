"use client"

import type { ChatStatus, UIMessage } from "ai"
import { PanelLeftIcon } from "lucide-react"
import { useRouter, useSearchParams } from "next/navigation"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import type { AgentSessionsGetSessionVercelResponse } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ArtifactPanelContext } from "@/components/chat/artifact-mention"
import { ChatInterface } from "@/components/chat/chat-interface"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/resizable"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { ArtifactPanel } from "@/components/workspace-chat/artifacts/artifact-panel"
import { useArtifactInvalidation } from "@/hooks/use-artifact-invalidation"
import { useRemoveSessionArtifact } from "@/hooks/use-chat"
import {
  formatDocumentTitle,
  useDocumentTitle,
} from "@/hooks/use-document-title"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useWorkspaceChatArtifacts } from "@/hooks/use-workspace-chat-artifacts"
import { useWorkspaceId } from "@/providers/workspace-id"
import type {
  ArtifactType,
  WorkspaceChatArtifact,
} from "@/types/workspace-chat-artifacts"

const EMPTY_MESSAGES: UIMessage[] = []
const EMPTY_ARTIFACTS: WorkspaceChatArtifact[] = []
const ARTIFACT_QUERY_PARAM = "artifact"
const ARTIFACT_TAB_QUERY_PARAM = "tab"
const PRESET_QUERY_PARAM = "preset"
const PROMPT_QUERY_PARAM = "prompt"
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const ARTIFACT_TYPES = new Set<ArtifactType>([
  "case",
  "workflow",
  "run",
  "table",
  "agent",
  "form",
  "alert",
  "integration",
  "secret",
  "generic",
])

function parseArtifactQueryValue(value: string | null): string | null {
  if (!value) {
    return null
  }
  const separatorIndex = value.indexOf(":")
  if (separatorIndex <= 0 || separatorIndex === value.length - 1) {
    return null
  }
  const type = value.slice(0, separatorIndex)
  if (!ARTIFACT_TYPES.has(type as ArtifactType)) {
    return null
  }
  return value
}

function parseArtifactTabQueryValue(value: string | null): string | null {
  if (!value || !/^[a-z0-9-]+$/.test(value)) {
    return null
  }
  return value
}

function sessionArtifacts(
  chat: AgentSessionsGetSessionVercelResponse | undefined
): WorkspaceChatArtifact[] {
  if (!chat || !("artifacts" in chat) || !Array.isArray(chat.artifacts)) {
    return EMPTY_ARTIFACTS
  }
  return chat.artifacts as WorkspaceChatArtifact[]
}

/**
 * Workspace chat surface. When `chatId` is provided (deep link via
 * /chat/:chatId) it opens that session; otherwise it starts a fresh draft.
 *
 * `chatId` is the chat session id (a.k.a. sessionId) — the chat client names
 * it `chatId` everywhere, so the prop matches that convention.
 */
export function WorkspaceChatView({ chatId }: { chatId?: string }) {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const searchParams = useSearchParams()
  const initialArtifactKeyRef = useRef(
    parseArtifactQueryValue(searchParams.get(ARTIFACT_QUERY_PARAM))
  )
  const initialArtifactTabRef = useRef(
    parseArtifactTabQueryValue(searchParams.get(ARTIFACT_TAB_QUERY_PARAM))
  )
  const rawPresetParam = !chatId ? searchParams.get(PRESET_QUERY_PARAM) : null
  const initialPresetId =
    rawPresetParam && UUID_RE.test(rawPresetParam) ? rawPresetParam : null
  const rawPromptParam = !chatId ? searchParams.get(PROMPT_QUERY_PARAM) : null
  const initialPrompt = rawPromptParam?.trim() ? rawPromptParam : undefined
  const canAccessMissionControl = useScopeCheck(
    undefined,
    ["agent:execute", "agent:read"],
    { all: true }
  )
  const { hasEntitlement, isLoading } = useEntitlements()
  const workspaceChatEnabled = hasEntitlement("workspace_chat")

  const [messages, setMessages] = useState<UIMessage[]>(EMPTY_MESSAGES)
  const [chatStatus, setChatStatus] = useState<ChatStatus>("ready")
  const [chat, setChat] = useState<
    AgentSessionsGetSessionVercelResponse | undefined
  >()
  const [isPanelCollapsed, setIsPanelCollapsed] = useState(true)
  useDocumentTitle(
    formatDocumentTitle(
      "Chat",
      chatId && chat?.id === chatId ? chat.title : null
    )
  )
  const [artifactTab, setArtifactTab] = useState<string | null>(
    initialArtifactTabRef.current
  )
  const { removeArtifact } = useRemoveSessionArtifact(workspaceId)
  const persistedArtifacts = useMemo(() => sessionArtifacts(chat), [chat])
  const closePersistedArtifact = useCallback(
    (type: ArtifactType, id: string) => {
      if (!chat || !("artifacts" in chat)) {
        return
      }
      void removeArtifact({
        sessionId: chat.id,
        artifactType: type,
        artifactId: id,
      })
    },
    [chat, removeArtifact]
  )
  const { handleArtifactStreamPart, handleStreamData } =
    useArtifactInvalidation(workspaceId)
  const artifactsState = useWorkspaceChatArtifacts(messages, {
    enabled: true,
    initialActiveArtifactKey: initialArtifactKeyRef.current,
    persistedArtifacts,
    isStreaming: chatStatus === "submitted" || chatStatus === "streaming",
    onArtifactStreamPart: handleArtifactStreamPart,
    onCloseArtifact: closePersistedArtifact,
  })
  const artifactCount = artifactsState.artifacts.length
  const hasArtifacts = artifactCount > 0

  // Auto-expand on the first artifact arrival of an empty→non-empty transition,
  // and auto-collapse once all artifacts go away. Track previous state via ref
  // so manual collapse persists while artifacts remain.
  const prevHasArtifactsRef = useRef(false)
  useEffect(() => {
    const next = artifactCount > 0
    if (next && !prevHasArtifactsRef.current) {
      setIsPanelCollapsed(false)
    } else if (!next && prevHasArtifactsRef.current) {
      setIsPanelCollapsed(true)
    }
    prevHasArtifactsRef.current = next
  }, [artifactCount])

  useEffect(() => {
    if (chat === undefined && !hasArtifacts) {
      return
    }

    const url = new URL(window.location.href)
    if (artifactsState.activeArtifactKey) {
      url.searchParams.set(
        ARTIFACT_QUERY_PARAM,
        artifactsState.activeArtifactKey
      )
      if (artifactTab) {
        url.searchParams.set(ARTIFACT_TAB_QUERY_PARAM, artifactTab)
      } else {
        url.searchParams.delete(ARTIFACT_TAB_QUERY_PARAM)
      }
    } else {
      url.searchParams.delete(ARTIFACT_QUERY_PARAM)
      url.searchParams.delete(ARTIFACT_TAB_QUERY_PARAM)
    }
    url.hash = ""
    window.history.replaceState(window.history.state, "", url.toString())
  }, [artifactTab, artifactsState.activeArtifactKey, chat, hasArtifacts])

  const collapsePanel = useCallback(() => setIsPanelCollapsed(true), [])
  const expandPanel = useCallback(() => setIsPanelCollapsed(false), [])

  const { openArtifact: openArtifactTab } = artifactsState
  const openArtifact = useCallback(
    (artifact: WorkspaceChatArtifact) => {
      openArtifactTab(artifact)
      expandPanel()
    },
    [openArtifactTab, expandPanel]
  )

  useEffect(() => {
    if (isLoading || canAccessMissionControl === undefined) {
      return
    }
    if (!canAccessMissionControl) {
      router.replace(`/workspaces/${workspaceId}`)
    }
  }, [canAccessMissionControl, isLoading, router, workspaceId])

  if (isLoading || canAccessMissionControl === undefined) {
    return <CenteredSpinner />
  }

  if (!canAccessMissionControl) {
    return <CenteredSpinner />
  }

  if (!workspaceChatEnabled) {
    return (
      <div className="size-full overflow-auto">
        <div className="mx-auto flex h-full w-full max-w-3xl flex-1 items-center justify-center py-12">
          <EntitlementRequiredEmptyState
            title="Upgrade required"
            description="Chat is unavailable on your current plan."
          />
        </div>
      </div>
    )
  }

  const showExpandButton = hasArtifacts && isPanelCollapsed
  const showArtifactPanel = hasArtifacts && !isPanelCollapsed

  return (
    <ResizablePanelGroup
      direction="horizontal"
      className="relative size-full min-h-0 overflow-hidden"
    >
      <ResizablePanel
        id="workspace-chat"
        order={1}
        defaultSize={showArtifactPanel ? 50 : 100}
        minSize={30}
        className="min-w-0"
      >
        <div className="flex size-full min-w-[320px] flex-col">
          <ArtifactPanelContext.Provider value={openArtifact}>
            <ChatInterface
              chatId={chatId}
              entityType="copilot"
              entityId={workspaceId}
              bodyClassName="min-h-0"
              placeholder="Ask Tracecat..."
              surface="workspace-chat"
              initialPresetId={initialPresetId}
              initialPrompt={initialPrompt}
              onMessagesChange={setMessages}
              onData={handleStreamData}
              onStatusChange={setChatStatus}
              onChatChange={setChat}
              headerActions={
                <>
                  {showExpandButton ? (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          size="sm"
                          variant="ghost"
                          className="size-6 p-0"
                          onClick={expandPanel}
                          aria-label="Show artifacts"
                        >
                          <PanelLeftIcon className="size-4 -scale-x-100" />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent side="bottom">
                        Show artifacts
                      </TooltipContent>
                    </Tooltip>
                  ) : null}
                </>
              }
            />
          </ArtifactPanelContext.Provider>
        </div>
      </ResizablePanel>

      {showArtifactPanel ? (
        <>
          <ResizableHandle className="z-10 -mx-1 w-2 bg-transparent after:w-px after:bg-border" />
          <ResizablePanel
            id="workspace-chat-artifacts"
            order={2}
            defaultSize={50}
            minSize={30}
            maxSize={70}
            className="min-w-0"
          >
            <ArtifactPanel
              artifacts={artifactsState.artifacts}
              activeArtifactKey={artifactsState.activeArtifactKey}
              setActiveArtifactKey={artifactsState.setActiveArtifactKey}
              closeArtifact={artifactsState.closeArtifact}
              workspaceId={workspaceId}
              artifactTab={artifactTab}
              setArtifactTab={setArtifactTab}
              onCollapse={collapsePanel}
            />
          </ResizablePanel>
        </>
      ) : null}
    </ResizablePanelGroup>
  )
}
