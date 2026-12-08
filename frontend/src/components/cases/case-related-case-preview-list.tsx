"use client"

import Link from "next/link"
import type { CaseReadMinimal } from "@/client"
import {
  PRIORITIES,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import { ScrollArea } from "@/components/ui/scroll-area"
import { caseHref } from "@/lib/cases/urls"

/**
 * Compact case rows for hover cards: case ID, status / priority / severity
 * icons, then the title. Render inside a `HoverCardContent` with `p-1`: the
 * rows carry their own padding, and a long title truncates instead of
 * widening the card. Each row links to its case.
 */
export function CaseRelatedCasePreviewList({
  cases,
  workspaceId,
}: {
  cases: readonly CaseReadMinimal[]
  workspaceId: string
}) {
  return (
    // Same height caps and Radix viewport overrides as the task preview list,
    // so the list scrolls and a long title truncates.
    <ScrollArea
      hideScrollbar
      className="max-h-64 [&_[data-radix-scroll-area-viewport]]:max-h-64 [&_[data-radix-scroll-area-viewport]>div]:!block [&_[data-radix-scroll-area-viewport]>div]:!w-full [&_[data-radix-scroll-area-viewport]>div]:!min-w-0 [&_[data-radix-scroll-area-viewport]>div]:!max-w-full"
    >
      {cases.map((caseData) => {
        const properties = [
          STATUSES[caseData.status],
          PRIORITIES[caseData.priority],
          SEVERITIES[caseData.severity],
        ]
        return (
          <Link
            key={caseData.id}
            href={caseHref(workspaceId, caseData.id)}
            className="flex min-w-0 items-center gap-2 rounded-sm px-2 py-1 hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          >
            <span className="w-[4.5rem] shrink-0 truncate font-mono text-[11px] text-muted-foreground">
              {caseData.short_id}
            </span>
            <span className="flex shrink-0 items-center gap-1 text-muted-foreground">
              {properties.map((property) =>
                property ? (
                  <property.icon
                    key={property.label}
                    aria-label={property.label}
                    className="size-3.5"
                  />
                ) : null
              )}
            </span>
            <span className="min-w-0 truncate text-xs">{caseData.summary}</span>
          </Link>
        )
      })}
    </ScrollArea>
  )
}
