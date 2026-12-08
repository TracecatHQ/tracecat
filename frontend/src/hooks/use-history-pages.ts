"use client"

import { useMemo } from "react"
import type { ApiError, UserRead } from "@/client"
import { usersById } from "@/components/audit/change-actor"
import type { User } from "@/lib/auth"
import { retryHandler } from "@/lib/errors"
import { useInfiniteQuery } from "@/lib/query"

/** One page of a history API: its entries and the people their actors name. */
export interface HistoryPage<TItem> {
  items: TItem[]
  users?: UserRead[]
  has_more?: boolean
  next_cursor?: string | null
}

/** A history, newest first, with its load-more controls. */
export interface HistoryPages<TItem> {
  items: readonly TItem[]
  /** The people the loaded pages name, by user ID. */
  users: Record<string, User>
  isLoading: boolean
  error: ApiError | null
  hasNextPage: boolean
  isFetchingNextPage: boolean
  fetchNextPage: () => void
}

/**
 * Lists a history (a table row's changes, a table's schema changes) one page
 * at a time. Failures render inline, so they raise no toast.
 *
 * @param queryKey Where the history is cached; put it under the key the
 *   writes it records invalidate, so they refresh it.
 * @param fetchPage Fetches the page after ``cursor`` (null for the first).
 */
export function useHistoryPages<TItem>({
  queryKey,
  fetchPage,
  enabled = true,
}: {
  queryKey: readonly unknown[]
  fetchPage: (cursor: string | null) => Promise<HistoryPage<TItem>>
  enabled?: boolean
}): HistoryPages<TItem> {
  const query = useInfiniteQuery<
    HistoryPage<TItem>,
    ApiError,
    { pages: HistoryPage<TItem>[] },
    readonly unknown[],
    string | null
  >({
    queryKey,
    queryFn: ({ pageParam }) => fetchPage(pageParam),
    initialPageParam: null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    enabled,
    retry: retryHandler,
    meta: { suppressErrorToast: true },
  })
  const pages = query.data?.pages
  const items = useMemo(
    () => pages?.flatMap((page) => page.items) ?? [],
    [pages]
  )
  const users = useMemo(
    () => usersById(pages?.flatMap((page) => page.users ?? []) ?? []),
    [pages]
  )
  return {
    items,
    users,
    isLoading: query.isLoading,
    error: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}
