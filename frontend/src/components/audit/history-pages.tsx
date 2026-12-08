"use client"

import type { ReactNode } from "react"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import type { HistoryPages } from "@/hooks/use-history-pages"
import { formatRelative } from "@/lib/time"

/**
 * A history list's states: a spinner while the first page loads, the error
 * with its message, ``empty`` when there is nothing, else ``children`` and a
 * load-more button while more pages exist.
 */
export function HistoryPagesView<TItem>({
  history,
  empty,
  children,
}: {
  history: HistoryPages<TItem>
  empty: ReactNode
  children: ReactNode
}) {
  if (history.isLoading) {
    return (
      <div className="flex justify-center py-6">
        <Spinner aria-label="Loading history" />
      </div>
    )
  }
  // A failed "load more" keeps the pages already shown; see below.
  if (history.error && history.items.length === 0) {
    return (
      <p className="text-xs text-destructive">
        Couldn&apos;t load the history: {history.error.message}
      </p>
    )
  }
  if (history.items.length === 0) {
    return <p className="text-xs text-muted-foreground">{empty}</p>
  }
  return (
    <div className="flex flex-col gap-3">
      {children}
      {history.hasNextPage && (
        <Button
          size="sm"
          variant="outline"
          className="self-center"
          disabled={history.isFetchingNextPage}
          onClick={history.fetchNextPage}
        >
          {history.isFetchingNextPage ? "Loading..." : "Load more"}
        </Button>
      )}
      {history.error && (
        <p className="self-center text-xs text-destructive">
          Couldn&apos;t load more: {history.error.message}
        </p>
      )}
    </div>
  )
}

/** When a history entry was recorded, relative, with the full time on hover. */
export function HistoryTime({ createdAt }: { createdAt: string }) {
  return (
    <time
      className="text-muted-foreground"
      dateTime={createdAt}
      title={new Date(createdAt).toLocaleString()}
    >
      {formatRelative(createdAt)}
    </time>
  )
}
