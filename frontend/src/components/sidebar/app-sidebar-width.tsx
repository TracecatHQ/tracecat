"use client"

import {
  type PointerEvent as ReactPointerEvent,
  useCallback,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react"
import { useSidebar } from "@/components/ui/sidebar"
import { cn } from "@/lib/utils"

const STORAGE_KEY = "tracecat:app-sidebar-width"
/** Icon rail plus the secondary panel, in px. */
export const APP_SIDEBAR_DEFAULT_WIDTH = 240
export const APP_SIDEBAR_MIN_WIDTH = 208
export const APP_SIDEBAR_MAX_WIDTH = 416
/** Dragging this far below the minimum width closes the panel. */
const CLOSE_OVERSHOOT = 48
/** Pointer travel below this counts as a click, not a drag. */
const CLICK_TOLERANCE = 3

const listeners = new Set<() => void>()
let currentWidth: number | null = null

function clampWidth(width: number): number {
  return Math.min(
    APP_SIDEBAR_MAX_WIDTH,
    Math.max(APP_SIDEBAR_MIN_WIDTH, Math.round(width))
  )
}

function readWidth(): number {
  if (currentWidth !== null) {
    return currentWidth
  }
  let stored = Number.NaN
  try {
    stored = Number(window.localStorage.getItem(STORAGE_KEY))
  } catch {
    // Storage can be unavailable; fall back to the default width.
  }
  currentWidth =
    Number.isFinite(stored) && stored > 0
      ? clampWidth(stored)
      : APP_SIDEBAR_DEFAULT_WIDTH
  return currentWidth
}

function writeWidth(width: number, persist: boolean) {
  currentWidth = clampWidth(width)
  if (persist) {
    try {
      window.localStorage.setItem(STORAGE_KEY, String(currentWidth))
    } catch {
      // The width still applies for this page load.
    }
  }
  for (const listener of listeners) {
    listener()
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

/**
 * Sidebar widths for the workspace `SidebarProvider`: expanded is the icon
 * rail plus the secondary panel at the width the user dragged it to; the
 * inset variant adds 1rem to the collapsed width, which leaves exactly the
 * icon rail.
 */
export function useAppSidebarStyle(): Record<string, string> {
  const width = useSyncExternalStore(
    subscribe,
    readWidth,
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
 * The secondary panel's right border. Drag it to resize the panel between
 * its minimum and maximum width, drag past the minimum to close the panel,
 * and click it to close or reopen the panel.
 */
export function AppSidebarResizeHandle({ className }: { className?: string }) {
  const { open, setOpen, toggleSidebar } = useSidebar()
  const drag = useRef<{
    startX: number
    startWidth: number
    /** Width to return to when the drag ends with the panel closed. */
    restoreWidth: number
    moved: boolean
    closed: boolean
  }>()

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
          ? readWidth()
          : APP_SIDEBAR_MIN_WIDTH - CLOSE_OVERSHOOT,
        restoreWidth: readWidth(),
        moved: false,
        closed: !open,
      }
    },
    [open]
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
      writeWidth(width, false)
    },
    [open, setOpen]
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
        writeWidth(state.closed ? state.restoreWidth : readWidth(), true)
      } else {
        toggleSidebar()
      }
    },
    [toggleSidebar]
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
