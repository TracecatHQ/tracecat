"use client"

import type { ReactNode } from "react"

/**
 * Sticky Git sync composer that separates the main input from its toolbar and
 * actions.
 */
export function GitSyncActionBar({
  label,
  children,
  toolbar,
  actions,
}: {
  label: string
  /** Main input area at the top of the box (commit message, commit picker). */
  children: ReactNode
  /** Left side of the bottom row: pickers and option chips. */
  toolbar?: ReactNode
  /** Right side of the bottom row: Preview and the primary action. */
  actions: ReactNode
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className="sticky bottom-0 z-10 mt-auto min-w-0 border-t bg-background px-5 py-3"
    >
      <div className="flex w-full min-w-0 flex-col rounded-lg border bg-background focus-within:ring-1 focus-within:ring-inset focus-within:ring-ring">
        <div className="w-full min-w-0">{children}</div>
        <div className="flex flex-wrap items-center gap-2 px-2 pb-2">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
            {toolbar}
          </div>
          <div className="flex shrink-0 items-center gap-2">{actions}</div>
        </div>
      </div>
    </div>
  )
}
