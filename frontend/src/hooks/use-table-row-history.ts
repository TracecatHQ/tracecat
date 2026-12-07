import {
  type ApiError,
  type TableRowChangeRead,
  type TableRowHistoryRead,
  tablesListRowHistory,
  type UserRead,
} from "@/client"
import { useInfiniteQuery } from "@/lib/query"

const ROW_HISTORY_PAGE_SIZE = 25
const EMPTY_CHANGES: readonly TableRowChangeRead[] = []
const EMPTY_USERS: readonly UserRead[] = []

/** Identifies one table row. */
export interface TableRowHistoryScope {
  workspaceId: string
  tableId: string
  rowId: string
}

/**
 * A table row's recorded changes, newest first, a page at a time, with the
 * people their actors name. Fetches only while `enabled`.
 */
export function useTableRowHistory(
  { workspaceId, tableId, rowId }: TableRowHistoryScope,
  options: { enabled?: boolean } = {}
) {
  const enabled = options.enabled ?? true
  const query = useInfiniteQuery<
    TableRowHistoryRead,
    ApiError,
    { pages: TableRowHistoryRead[] },
    readonly unknown[],
    string | null
  >({
    queryKey: ["rows", "history", tableId, rowId, workspaceId],
    queryFn: ({ pageParam }) =>
      tablesListRowHistory({
        workspaceId,
        tableId,
        rowId,
        limit: ROW_HISTORY_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.next_cursor ?? undefined) : undefined,
    enabled: enabled && Boolean(workspaceId && tableId && rowId),
  })

  const pages = query.data?.pages
  return {
    changes: pages?.flatMap((page) => page.items) ?? EMPTY_CHANGES,
    users: pages?.flatMap((page) => page.users ?? []) ?? EMPTY_USERS,
    changesIsLoading: query.isLoading,
    changesError: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: query.fetchNextPage,
  }
}
