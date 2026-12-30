"use client"

import { useMemo } from "react"
import type { CaseDurationLookups } from "@/components/cases/case-duration-fields"
import { useWorkspaceAssigneeFilterOptions } from "@/hooks/use-workspace"
import {
  useCaseDropdownDefinitions,
  useCaseFields,
  useCaseTagCatalog,
} from "@/lib/hooks"

/**
 * Load the workspace's tags, custom fields, dropdowns and members, used to
 * show and edit case duration anchors. Fetches nothing while `enabled` is
 * false or there is no workspace ID.
 */
export function useCaseDurationLookups(
  workspaceId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
): CaseDurationLookups {
  const isEnabled = enabled && Boolean(workspaceId)
  const { caseTags } = useCaseTagCatalog(workspaceId ?? "", {
    enabled: isEnabled,
  })
  const { caseFields } = useCaseFields(workspaceId ?? "", isEnabled)
  const { dropdownDefinitions } = useCaseDropdownDefinitions(
    workspaceId ?? "",
    isEnabled
  )
  const { filterAssignees } = useWorkspaceAssigneeFilterOptions(
    workspaceId ?? "",
    {
      enabled: isEnabled,
    }
  )

  return useMemo<CaseDurationLookups>(
    () => ({
      tags: caseTags,
      fields: caseFields,
      dropdowns: dropdownDefinitions,
      members: filterAssignees,
    }),
    [caseTags, caseFields, dropdownDefinitions, filterAssignees]
  )
}
