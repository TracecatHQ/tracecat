"use client"

import { useMemo } from "react"
import type { CaseDurationLookups } from "@/components/cases/case-duration-anchors"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { createCaseFieldDisplayNameMap } from "@/lib/case-field-display"
import {
  useCaseDropdownDefinitions,
  useCaseFields,
  useCaseTagCatalog,
} from "@/lib/hooks"

/** Workspace data that names the fields and values duration anchors refer to. */
export interface CaseDurationLookupsResult {
  /** Tags, custom fields, dropdowns and members, for change anchors. */
  lookups: CaseDurationLookups
  /** Tag names by tag ref, for legacy tag event filters. */
  tagLabelByRef: ReadonlyMap<string, string>
  /** Custom field display names by field ID, for legacy field event filters. */
  fieldDisplayNameById: ReadonlyMap<string, string>
}

/**
 * Load the workspace's tags, custom fields, dropdowns and members, used to
 * show and edit case duration anchors. Fetches nothing while `enabled` is
 * false or there is no workspace ID.
 */
export function useCaseDurationLookups(
  workspaceId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
): CaseDurationLookupsResult {
  const isEnabled = enabled && Boolean(workspaceId)
  const { caseTags } = useCaseTagCatalog(workspaceId ?? "", {
    enabled: isEnabled,
  })
  const { caseFields } = useCaseFields(workspaceId ?? "", isEnabled)
  const { dropdownDefinitions } = useCaseDropdownDefinitions(
    workspaceId ?? "",
    isEnabled
  )
  const { members } = useWorkspaceMembers(workspaceId ?? "", {
    enabled: isEnabled,
  })

  const lookups = useMemo<CaseDurationLookups>(
    () => ({
      tags: caseTags,
      fields: caseFields,
      dropdowns: dropdownDefinitions,
      members,
    }),
    [caseTags, caseFields, dropdownDefinitions, members]
  )
  const tagLabelByRef = useMemo(
    () => new Map((caseTags ?? []).map((tag) => [tag.ref, tag.name])),
    [caseTags]
  )
  const fieldDisplayNameById = useMemo(
    () => createCaseFieldDisplayNameMap(caseFields),
    [caseFields]
  )

  return { lookups, tagLabelByRef, fieldDisplayNameById }
}
