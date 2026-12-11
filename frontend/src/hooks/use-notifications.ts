"use client"

import {
  type NotificationPreferenceRead,
  type NotificationRead,
  type NotificationUpdate,
  notificationsGetUnreadCount,
  notificationsListNotificationPreferences,
  notificationsListNotifications,
  notificationsMarkAllNotificationsRead,
  notificationsSetNotificationPreference,
  notificationsUpdateNotification,
} from "@/client"
import { toast } from "@/components/ui/use-toast"
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@/lib/query"

/** How often the unread count is re-read while the tab is visible. */
const UNREAD_COUNT_POLL_MS = 30_000

/** Which slice of the inbox to list. */
export type InboxFilter = "all" | "unread" | "archived"

const NOTIFICATIONS_KEY = ["notifications"] as const
const PAGE_SIZE = 50

/**
 * Poll the requesting user's unread notification count across workspaces.
 *
 * Polls every 30 seconds while the tab is visible and again on window focus.
 */
export function useUnreadNotificationCount() {
  return useQuery({
    queryKey: [...NOTIFICATIONS_KEY, "unread-count"],
    queryFn: () => notificationsGetUnreadCount({}),
    select: (data) => data.count,
    staleTime: 10_000,
    refetchOnWindowFocus: true,
    refetchInterval: () => {
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        return false
      }
      return UNREAD_COUNT_POLL_MS
    },
  })
}

/** List the requesting user's notifications, newest first, a page at a time. */
export function useNotificationInbox({
  filter,
  workspaceId,
}: {
  filter: InboxFilter
  workspaceId?: string
}) {
  return useInfiniteQuery({
    queryKey: [...NOTIFICATIONS_KEY, "list", filter, workspaceId ?? null],
    queryFn: ({ pageParam }: { pageParam: string | null }) =>
      notificationsListNotifications({
        limit: PAGE_SIZE,
        cursor: pageParam,
        unreadOnly: filter === "unread",
        archived: filter === "archived",
        workspaceId: workspaceId ?? null,
      }),
    initialPageParam: null,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.next_cursor ?? null) : null,
    refetchOnWindowFocus: true,
  })
}

/** Mark one notification read or unread, or archive or restore it. */
export function useUpdateNotification() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({
      notificationId,
      update,
    }: {
      notificationId: string
      update: NotificationUpdate
    }): Promise<NotificationRead> =>
      notificationsUpdateNotification({
        notificationId,
        requestBody: update,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: NOTIFICATIONS_KEY })
    },
  })
}

/** Mark every unread notification read, optionally in one workspace. */
export function useMarkAllNotificationsRead() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (workspaceId?: string) =>
      notificationsMarkAllNotificationsRead({
        requestBody: { read: true, workspace_id: workspaceId ?? null },
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: NOTIFICATIONS_KEY })
    },
  })
}

/** List every notification type and whether the requesting user receives it. */
export function useNotificationPreferences() {
  return useQuery({
    queryKey: [...NOTIFICATIONS_KEY, "preferences"],
    queryFn: (): Promise<NotificationPreferenceRead[]> =>
      notificationsListNotificationPreferences(),
  })
}

/** Turn one notification type on or off for the requesting user. */
export function useSetNotificationPreference() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ type, enabled }: { type: string; enabled: boolean }) =>
      notificationsSetNotificationPreference({
        typeKey: type,
        requestBody: { enabled },
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: [...NOTIFICATIONS_KEY, "preferences"],
      })
      toast({ title: "Notification preference saved" })
    },
  })
}
