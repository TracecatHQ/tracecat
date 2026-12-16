"use client"

import { TagIcon } from "lucide-react"
import type { TagUpdate } from "@/client"
import { CaseSettingsEmptyState } from "@/components/cases/case-settings-page"
import { TagsTable } from "@/components/cases/tags-table"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TablePage } from "@/components/page-toolbar"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { useCaseTagCatalog } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Case tags configuration page. */
export function TagsView() {
  const workspaceId = useWorkspaceId()
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()

  const {
    caseTags,
    caseTagsIsLoading,
    caseTagsError,
    deleteCaseTag,
    deleteCaseTagIsPending,
    updateCaseTag,
    updateCaseTagIsPending,
  } = useCaseTagCatalog(workspaceId)

  const handleDeleteTag = async (tagId: string) => {
    await deleteCaseTag({ tagId, workspaceId })
  }

  const handleUpdateTag = async (tagId: string, params: TagUpdate) => {
    await updateCaseTag({
      tagId,
      workspaceId,
      requestBody: params,
    })
  }

  if (workspaceLoading || caseTagsIsLoading) {
    return <CenteredSpinner />
  }

  if (workspaceError) {
    return (
      <AlertNotification
        level="error"
        message="Error loading workspace info."
      />
    )
  }

  if (!workspace) {
    return <AlertNotification level="error" message="Workspace not found." />
  }

  if (caseTagsError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading tags: ${caseTagsError.message}`}
      />
    )
  }

  if (!caseTags || caseTags.length === 0) {
    return (
      <CaseSettingsEmptyState
        icon={<TagIcon className="size-6" />}
        title="No tags defined yet"
        description="Tags label cases so they are easy to filter. Create your first one from the top bar."
      />
    )
  }

  return (
    <TablePage>
      <TagsTable
        tags={caseTags}
        onDeleteTag={handleDeleteTag}
        onUpdateTag={handleUpdateTag}
        isDeleting={deleteCaseTagIsPending}
        isUpdating={updateCaseTagIsPending}
      />
    </TablePage>
  )
}
