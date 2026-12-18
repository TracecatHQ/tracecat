"use client"

import { TagIcon } from "lucide-react"
import type { TagUpdate } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TablePage } from "@/components/page-toolbar"
import { TagCatalogTable } from "@/components/tags/tag-catalog-table"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { useAgentTagCatalog } from "@/hooks/use-agent-presets"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Render the workspace agent tag catalog. */
export function AgentTagsView() {
  const workspaceId = useWorkspaceId()
  const canUpdateAgent = useScopeCheck("agent:update") === true
  const canDeleteAgent = useScopeCheck("agent:delete") === true

  const {
    agentTags,
    agentTagsIsLoading,
    agentTagsError,
    deleteAgentTag,
    deleteAgentTagIsPending,
    updateAgentTag,
    updateAgentTagIsPending,
  } = useAgentTagCatalog(workspaceId)

  const handleDeleteTag = async (tagId: string) => {
    await deleteAgentTag({ tagId })
  }

  const handleUpdateTag = async (tagId: string, params: TagUpdate) => {
    await updateAgentTag({ tagId, ...params })
  }

  if (agentTagsIsLoading) {
    return <CenteredSpinner />
  }

  if (agentTagsError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading tags: ${agentTagsError.message}`}
      />
    )
  }

  if (!agentTags || agentTags.length === 0) {
    return (
      <TablePage>
        <Empty className="flex-1">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <TagIcon className="size-6" />
            </EmptyMedia>
            <EmptyTitle>No tags defined yet</EmptyTitle>
            <EmptyDescription>
              Create a tag to group and filter agents.
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      </TablePage>
    )
  }

  return (
    <TablePage>
      <TagCatalogTable
        tags={agentTags}
        onDeleteTag={handleDeleteTag}
        onUpdateTag={handleUpdateTag}
        isDeleting={deleteAgentTagIsPending}
        isUpdating={updateAgentTagIsPending}
        canUpdateTag={canUpdateAgent}
        canDeleteTag={canDeleteAgent}
        resourceLabel="agents"
      />
    </TablePage>
  )
}
