import { usePathname } from "next/navigation"
import { useSyncExternalStore } from "react"

/**
 * Fired on `window` to ask the mounted workspace chat for a fresh draft.
 *
 * The chat mirrors its session into the URL with `history.replaceState`, so
 * the draft route stays mounted at `/chat/:sessionId` and a link back to
 * `/chat` cannot reset it on its own.
 */
export const WORKSPACE_CHAT_NEW_EVENT = "tracecat:workspace-chat-new"

/** Fired on `window` after the workspace chat rewrites the URL in place. */
export const WORKSPACE_CHAT_LOCATION_EVENT = "tracecat:workspace-chat-location"

function subscribe(onChange: () => void): () => void {
  window.addEventListener(WORKSPACE_CHAT_LOCATION_EVENT, onChange)
  window.addEventListener("popstate", onChange)
  return () => {
    window.removeEventListener(WORKSPACE_CHAT_LOCATION_EVENT, onChange)
    window.removeEventListener("popstate", onChange)
  }
}

function getPathname(): string {
  return window.location.pathname
}

function getServerPathname(): null {
  return null
}

/**
 * The browser pathname, including the in-place URL rewrites the workspace chat
 * makes, which `usePathname` does not report.
 */
export function useWorkspaceChatPathname(): string | null {
  const routerPathname = usePathname()
  const locationPathname = useSyncExternalStore(
    subscribe,
    getPathname,
    getServerPathname
  )
  return locationPathname ?? routerPathname
}
