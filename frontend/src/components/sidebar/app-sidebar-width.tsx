"use client"

import {
  type PointerEvent as ReactPointerEvent,
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react"
import { useSidebar } from "@/components/ui/sidebar"
import { cn } from "@/lib/utils"

/** Width modes for page-link and item-list panels. */
export type AppSidebarWidthMode = "pages" | "list"

const STORAGE_KEYS: Record<AppSidebarWidthMode, string> = {
  pages: "tracecat:app-sidebar-width",
  list: "tracecat:app-sidebar-width:list",
}

/** Default expanded width in px for both modes. */
export const APP_SIDEBAR_DEFAULT_WIDTH = 240
/** Minimum expanded width in px for both modes. */
export const APP_SIDEBAR_MIN_WIDTH = 208
/** Maximum expanded width in px for each mode. */
export const APP_SIDEBAR_MAX_WIDTHS: Record<AppSidebarWidthMode, number> = {
  pages: 416,
  list: 560,
}
/** Dragging this far below the minimum width closes the panel. */
const CLOSE_OVERSHOOT = 48
/** Pointer travel below this counts as a click, not a drag. */
const CLICK_TOLERANCE = 3

const listeners = new Set<() => void>()
const currentWidths: Record<AppSidebarWidthMode, number | null> = {
  pages: null,
  list: null,
}
let activeMode: AppSidebarWidthMode = "pages"

function clampWidth(width: number, mode: AppSidebarWidthMode): number {
  return Math.min(
    APP_SIDEBAR_MAX_WIDTHS[mode],
    Math.max(APP_SIDEBAR_MIN_WIDTH, Math.round(width))
  )
}

function readWidth(mode: AppSidebarWidthMode): number {
  const currentWidth = currentWidths[mode]
  if (currentWidth !== null) {
    return currentWidth
  }
  let stored = Number.NaN
  try {
    stored = Number(window.localStorage.getItem(STORAGE_KEYS[mode]))
  } catch {
    // Storage can be unavailable; fall back to the default width.
  }
  const width =
    Number.isFinite(stored) && stored > 0
      ? clampWidth(stored, mode)
      : APP_SIDEBAR_DEFAULT_WIDTH
  currentWidths[mode] = width
  return width
}

function notifyListeners() {
  for (const listener of listeners) {
    listener()
  }
}

function writeWidth(
  width: number,
  mode: AppSidebarWidthMode,
  persist: boolean
) {
  const clampedWidth = clampWidth(width, mode)
  currentWidths[mode] = clampedWidth
  if (persist) {
    try {
      window.localStorage.setItem(STORAGE_KEYS[mode], String(clampedWidth))
    } catch {
      // The width still applies for this page load.
    }
  }
  notifyListeners()
}

function setActiveWidthMode(mode: AppSidebarWidthMode) {
  if (activeMode === mode) {
    return
  }
  activeMode = mode
  notifyListeners()
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

/**
 * Returns the shared sidebar styles for the active pages or list width.
 */
export function useAppSidebarStyle(): Record<string, string> {
  const width = useSyncExternalStore(
    subscribe,
    () => readWidth(activeMode),
    () => APP_SIDEBAR_DEFAULT_WIDTH
  )
  return useMemo(
    () => ({
      "--sidebar-width": `${width}px`,
      "--sidebar-width-icon": "2rem",
    }),
    [width]
  )
}

/**
 * Resize handle for a pages or list sidebar panel.
 */
export function AppSidebarResizeHandle({
  className,
  mode = "pages",
}: {
  className?: string
  mode?: AppSidebarWidthMode
}) {
  const { open, setOpen, toggleSidebar } = useSidebar()
  const drag = useRef<{
    startX: number
    startWidth: number
    /** Width to return to when the drag ends with the panel closed. */
    restoreWidth: number
    moved: boolean
    closed: boolean
  }>()

  useLayoutEffect(() => {
    setActiveWidthMode(mode)
  }, [mode])

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLButtonElement>) => {
      if (event.button !== 0) {
        return
      }
      event.currentTarget.setPointerCapture(event.pointerId)
      drag.current = {
        startX: event.clientX,
        // A closed panel reopens from its narrowest width.
        startWidth: open
          ? readWidth(mode)
          : APP_SIDEBAR_MIN_WIDTH - CLOSE_OVERSHOOT,
        restoreWidth: readWidth(mode),
        moved: false,
        closed: !open,
      }
    },
    [mode, open]
  )

  const onPointerMove = useCallback(
    (event: ReactPointerEvent<HTMLButtonElement>) => {
      const state = drag.current
      if (!state) {
        return
      }
      const delta = event.clientX - state.startX
      if (!state.moved && Math.abs(delta) < CLICK_TOLERANCE) {
        return
      }
      state.moved = true
      const width = state.startWidth + delta
      if (width < APP_SIDEBAR_MIN_WIDTH - CLOSE_OVERSHOOT) {
        if (open) {
          setOpen(false)
        }
        state.closed = true
        return
      }
      if (!open) {
        if (delta <= 0) {
          return
        }
        setOpen(true)
      }
      state.closed = false
      writeWidth(width, mode, false)
    },
    [mode, open, setOpen]
  )

  const onPointerUp = useCallback(
    (event: ReactPointerEvent<HTMLButtonElement>) => {
      const state = drag.current
      drag.current = undefined
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId)
      }
      if (!state) {
        return
      }
      if (state.moved) {
        writeWidth(
          state.closed ? state.restoreWidth : readWidth(mode),
          mode,
          true
        )
      } else {
        toggleSidebar()
      }
    },
    [mode, toggleSidebar]
  )

  return (
    <button
      type="button"
      aria-label={open ? "Resize or close panel" : "Open panel"}
      aria-expanded={open}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={() => {
        drag.current = undefined
      }}
      onClick={(event) => {
        // Pointer clicks toggle on pointer up; this covers clicks synthesized
        // by assistive technology, which send no pointer events.
        if (event.detail === 0) {
          toggleSidebar()
        }
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault()
          toggleSidebar()
        }
      }}
      className={cn(
        "absolute inset-y-0 right-0 z-20 hidden w-2 translate-x-1/2 cursor-col-resize touch-none select-none outline-none md:block",
        "after:absolute after:inset-y-2 after:left-1/2 after:w-px after:-translate-x-1/2 after:rounded-full after:bg-transparent after:transition-colors",
        "hover:after:bg-border focus-visible:after:bg-sidebar-ring active:after:bg-foreground/30",
        className
      )}
    />
  )
}
