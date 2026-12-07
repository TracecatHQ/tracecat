"use client"

import {
  type ApiError,
  type TableRowChangeRead,
  type TableRowHistoryRead,
  tablesListRowHistory,
  type UserRead,
} from "@/client"
import { retryHandler } from "@/lib/errors"
import { useInfiniteQuery } from "@/lib/query"

const PAGE_SIZE = 50
const EMPTY_ITEMS: readonly TableRowChangeRead[] = []
const EMPTY_USERS: readonly UserRead[] = []

/** One table row's history, newest first, with its load-more controls. */
export interface TableRowHistory {
  items: readonly TableRowChangeRead[]
  users: readonly UserRead[]
  isLoading: boolean
  error: ApiError | null
  hasNextPage: boolean
  isFetchingNextPage: boolean
  fetchNextPage: () => void
}

/**
 * Lists a table row's recorded changes (inserts, updates, deletes), newest
 * first, one page at a time, with the people their actors name. Failures
 * render inline, so they raise no toast.
 */
export function useTableRowHistory({
  workspaceId,
  tableId,
  rowId,
}: {
  workspaceId: string
  tableId: string
  rowId: string
}): TableRowHistory {
  const query = useInfiniteQuery<
    TableRowHistoryRead,
    ApiError,
    { pages: TableRowHistoryRead[] },
    readonly unknown[],
    string | null
  >({
    // Under ["rows", tableId], so row writes refresh it.
    queryKey: ["rows", tableId, rowId, "history", workspaceId],
    queryFn: ({ pageParam }) =>
      tablesListRowHistory({
        workspaceId,
        tableId,
        rowId,
        limit: PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    enabled: Boolean(workspaceId && tableId && rowId),
    retry: retryHandler,
    meta: { suppressErrorToast: true },
  })
  const pages = query.data?.pages
  return {
    items: pages?.flatMap((page) => page.items) ?? EMPTY_ITEMS,
    users: pages?.flatMap((page) => page.users ?? []) ?? EMPTY_USERS,
    isLoading: query.isLoading,
    error: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}
