"use client"

import {
  createContext,
  type PropsWithChildren,
  useContext,
  useMemo,
  useState,
} from "react"
import { createPortal } from "react-dom"

type HeaderActionsSlotContextValue = {
  slot: HTMLElement | null
  setSlot: (element: HTMLElement | null) => void
}

const HeaderActionsSlotContext =
  createContext<HeaderActionsSlotContextValue | null>(null)

/**
 * Connects page-owned top-level create/add actions to the right side of the
 * top breadcrumb header (`ControlsHeader` or `SettingsHeader`).
 */
export function HeaderActionsSlotProvider({ children }: PropsWithChildren) {
  const [slot, setSlot] = useState<HTMLElement | null>(null)
  const value = useMemo(() => ({ slot, setSlot }), [slot])
  return (
    <HeaderActionsSlotContext.Provider value={value}>
      {children}
    </HeaderActionsSlotContext.Provider>
  )
}

/** Marks where in the top breadcrumb header portalled page actions appear. */
export function HeaderActionsSlot() {
  const ctx = useContext(HeaderActionsSlotContext)
  // `contents` makes portalled children direct flex items of the header actions container.
  return <div ref={ctx?.setSlot} className="contents" />
}

/**
 * Renders page actions into the top breadcrumb header once the slot is mounted.
 * Falls back to rendering inline when mounted outside a shell provider (e.g. in
 * isolated unit tests).
 */
export function HeaderActionsPortal({ children }: PropsWithChildren) {
  const ctx = useContext(HeaderActionsSlotContext)
  if (!ctx) {
    return <>{children}</>
  }
  return ctx.slot ? createPortal(children, ctx.slot) : null
}
