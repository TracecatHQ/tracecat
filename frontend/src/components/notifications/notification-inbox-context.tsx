"use client"

import {
  createContext,
  type Dispatch,
  type SetStateAction,
  useCallback,
  useContext,
  useMemo,
  useState,
} from "react"
import type { NotificationRead, NotificationUpdate } from "@/client"
import {
  type InboxFilter,
  useUpdateNotification,
} from "@/hooks/use-notifications"

/** Sentinel workspace filter value representing every workspace. */
export const ALL_WORKSPACES = "all"

/** Shared client state between the inbox sidebar panel and detail pane. */
export interface NotificationInboxState {
  filter: InboxFilter
  setFilter: (next: InboxFilter) => void
  workspaceFilter: string
  setWorkspaceFilter: (next: string) => void
  workspaceId: string | undefined
  selected: NotificationRead | null
  setSelected: Dispatch<SetStateAction<NotificationRead | null>>
}

const NotificationInboxContext = createContext<NotificationInboxState | null>(
  null
)

/**
 * Provides shared filter and selection state for the notifications sidebar
 * panel and detail pane without issuing any network requests while idle.
 */
export function NotificationInboxProvider({
  children,
}: {
  children: React.ReactNode
}) {
  const [filter, setFilterState] = useState<InboxFilter>("all")
  const [workspaceFilter, setWorkspaceFilterState] = useState(ALL_WORKSPACES)
  const [selected, setSelected] = useState<NotificationRead | null>(null)

  const setFilter = useCallback((next: InboxFilter) => {
    setFilterState(next)
    setSelected(null)
  }, [])

  const setWorkspaceFilter = useCallback((next: string) => {
    setWorkspaceFilterState(next)
    setSelected(null)
  }, [])

  const workspaceId =
    workspaceFilter === ALL_WORKSPACES ? undefined : workspaceFilter

  const value = useMemo<NotificationInboxState>(
    () => ({
      filter,
      setFilter,
      workspaceFilter,
      setWorkspaceFilter,
      workspaceId,
      selected,
      setSelected,
    }),
    [
      filter,
      setFilter,
      workspaceFilter,
      setWorkspaceFilter,
      workspaceId,
      selected,
    ]
  )

  return (
    <NotificationInboxContext.Provider value={value}>
      {children}
    </NotificationInboxContext.Provider>
  )
}

/** Read the shared inbox filter and selection state. */
export function useNotificationInboxState(): NotificationInboxState {
  const context = useContext(NotificationInboxContext)
  if (!context) {
    throw new Error(
      "useNotificationInboxState must be used within a NotificationInboxProvider"
    )
  }
  return context
}

/**
 * Shared notification selection and update actions that keep the selected
 * notification in sync without clobbering newer selections or filter resets.
 */
export function useNotificationInboxActions() {
  const { setSelected } = useNotificationInboxState()
  const { mutate: updateNotification } = useUpdateNotification()

  const update = useCallback(
    (item: NotificationRead, change: NotificationUpdate) => {
      updateNotification(
        { notificationId: item.id, update: change },
        {
          // The user may have picked another item or changed the filter while
          // this was in flight: refresh the selection only if it is unchanged.
          onSuccess: (updated) =>
            setSelected((prev) => (prev?.id === updated.id ? updated : prev)),
        }
      )
    },
    [setSelected, updateNotification]
  )

  const select = useCallback(
    (item: NotificationRead) => {
      setSelected(item)
      if (!item.read_at) {
        update(item, { read: true })
      }
    },
    [setSelected, update]
  )

  return { select, update }
}
