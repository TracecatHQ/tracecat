"use client"

import type { CaseTaskStatus } from "@/client"
import { CaseTaskStatusIcon } from "@/components/cases/case-task-status"
import { ScrollArea } from "@/components/ui/scroll-area"

/** One row in {@link CaseTaskPreviewList}. */
export interface CaseTaskPreviewItem {
  id: string
  title: string
  status: CaseTaskStatus
}

/**
 * Compact status-icon + title list for task hover cards. Render inside a
 * `HoverCardContent` with `w-64 p-1`: the rows carry their own padding and a
 * long title truncates instead of widening the card.
 */
export function CaseTaskPreviewList({
  items,
}: {
  items: CaseTaskPreviewItem[]
}) {
  return (
    // Two caps, one height: max-h-56 on the root clips the card, and the same
    // cap on Radix's viewport is what actually makes it scroll — a percentage
    // height (`size-full`) against the root's auto height resolves to auto,
    // so without it the overflow is simply cut off. The inner override
    // neutralizes Radix's `display: table` sizing div, whose intrinsic sizing
    // would let a nowrap title inflate the card past w-64 instead of
    // truncating.
    <ScrollArea
      hideScrollbar
      className="max-h-56 [&_[data-radix-scroll-area-viewport]]:max-h-56 [&_[data-radix-scroll-area-viewport]>div]:!block [&_[data-radix-scroll-area-viewport]>div]:!w-full [&_[data-radix-scroll-area-viewport]>div]:!min-w-0 [&_[data-radix-scroll-area-viewport]>div]:!max-w-full"
    >
      {items.map((item) => (
        <div
          key={item.id}
          className="flex min-w-0 items-center gap-2 rounded-sm px-2 py-1"
        >
          <CaseTaskStatusIcon
            status={item.status}
            className="size-3.5 shrink-0"
          />
          <span className="truncate text-xs">{item.title}</span>
        </div>
      ))}
    </ScrollArea>
  )
}
