"use client"

import { useMemo } from "react"
import type { CaseDurationLookups } from "@/components/cases/case-duration-fields"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { getCaseDurationCapabilities } from "@/lib/case-durations"
import {
  useCaseDropdownDefinitions,
  useCaseFields,
  useCaseTagCatalog,
} from "@/lib/hooks"
import { useQuery } from "@/lib/query"

/**
 * Whether duration definitions can use field changes yet: not until the
 * upgrade finishes moving existing durations, about a day after upgrading.
 * False while loading or if the check fails, so the builder only offers
 * what every API version accepts.
 */
export function useCaseDurationChangeAnchors(
  workspaceId: string | undefined
): boolean {
  const { data } = useQuery({
    queryKey: ["case-duration-capabilities", workspaceId],
    queryFn: async () => await getCaseDurationCapabilities(workspaceId ?? ""),
    enabled: Boolean(workspaceId),
  })
  return data?.change_anchors ?? false
}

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
  const { members } = useWorkspaceMembers(workspaceId ?? "", {
    enabled: isEnabled,
  })

  return useMemo<CaseDurationLookups>(
    () => ({
      tags: caseTags,
      fields: caseFields,
      dropdowns: dropdownDefinitions,
      members,
    }),
    [caseTags, caseFields, dropdownDefinitions, members]
  )
}
