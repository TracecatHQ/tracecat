"use client"

import { CheckIcon } from "lucide-react"
import { TriageNeedsReviewBadge } from "@/components/cases/triage-needs-review-badge"
import { Badge } from "@/components/ui/badge"
import { useWorkspaceMembers } from "@/hooks/use-workspace"

/** Props for {@link TriageReviewBadge}. */
export interface TriageReviewBadgeProps {
  workspaceId: string
  /** A triage run or eval row, as the API returns it. */
  triage: {
    needs_review?: boolean
    human_decided_by?: string | null
    human_decided_at?: string | null
  }
}

/**
 * The review state of a case whose run asked for review: "Needs review" until
 * a person decides the case, then a muted "Reviewed" with who and when on
 * hover. Renders nothing for a run that did not ask for review.
 */
export function TriageReviewBadge({
  workspaceId,
  triage,
}: TriageReviewBadgeProps) {
  const decided = Boolean(triage.needs_review && triage.human_decided_at)
  const { members } = useWorkspaceMembers(workspaceId, { enabled: decided })
  if (!triage.needs_review) {
    return null
  }
  if (!triage.human_decided_at) {
    return <TriageNeedsReviewBadge />
  }
  const member = members?.find(
    ({ user_id }) => user_id === triage.human_decided_by
  )
  const name = member
    ? [member.first_name, member.last_name].filter(Boolean).join(" ") ||
      member.email
    : "an analyst"
  const when = new Date(triage.human_decided_at).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  })
  const detail = `Reviewed by ${name} on ${when}`
  return (
    <Badge
      variant="outline"
      title={detail}
      className="shrink-0 gap-1 whitespace-nowrap px-1.5 py-0 text-[11px] font-normal leading-[18px] text-muted-foreground"
    >
      <CheckIcon aria-hidden className="size-3" />
      Reviewed
      <span className="sr-only">{detail.slice("Reviewed".length)}</span>
    </Badge>
  )
}
