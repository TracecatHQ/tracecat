"use client"

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react"

const SETTINGS_SECTIONS = [
  "profile",
  "appearance",
  "security",
  "linked-accounts",
  "workspace-general",
  "workspace-runtime",
  "workspace-cases",
  "workspace-models",
  "workspace-files",
] as const

export type SettingsSection = (typeof SETTINGS_SECTIONS)[number]

function isSettingsSection(value: string | null): value is SettingsSection {
  return SETTINGS_SECTIONS.some((section) => section === value)
}

interface SettingsModalContextValue {
  open: boolean
  setOpen: (open: boolean) => void
  activeSection: SettingsSection
  setActiveSection: (section: SettingsSection) => void
}

const SettingsModalContext = createContext<SettingsModalContextValue | null>(
  null
)

export function SettingsModalProvider({
  children,
}: {
  children: React.ReactNode
}) {
  const [open, setOpenRaw] = useState(false)
  const [activeSection, setActiveSection] = useState<SettingsSection>("profile")

  const setOpen = useCallback((value: boolean) => {
    setOpenRaw(value)
    if (!value) {
      setActiveSection("profile")
    }
  }, [])

  return (
    <SettingsModalContext.Provider
      value={{ open, setOpen, activeSection, setActiveSection }}
    >
      {children}
    </SettingsModalContext.Provider>
  )
}

export function useSettingsModal() {
  const ctx = useContext(SettingsModalContext)
  if (!ctx) {
    throw new Error(
      "useSettingsModal must be used within SettingsModalProvider"
    )
  }
  return ctx
}

function readSettingsSection(): SettingsSection | null {
  const section = new URLSearchParams(window.location.search).get("settings")
  return isSettingsSection(section) ? section : null
}

/**
 * Open Settings from `?settings=<section>` once `signedIn`. Captured on mount,
 * before any landing redirect drops it.
 */
export function useSettingsDeepLink(signedIn: boolean) {
  const { setOpen, setActiveSection } = useSettingsModal()
  const pending = useRef<SettingsSection | null>(null)

  useEffect(() => {
    pending.current = readSettingsSection()
  }, [])

  useEffect(() => {
    const section = pending.current
    if (!signedIn || !section) return
    pending.current = null
    // Strip only once signed in, so a sign-in redirect's return URL keeps it.
    const url = new URL(window.location.href)
    url.searchParams.delete("settings")
    window.history.replaceState(window.history.state, "", url.toString())
    setActiveSection(section)
    setOpen(true)
  }, [signedIn, setOpen, setActiveSection])
}
