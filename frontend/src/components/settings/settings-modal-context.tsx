"use client"

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react"
import { toast } from "@/components/ui/use-toast"
import {
  type ChannelLinkErrorCode,
  channelLinkFailure,
  isChannelLinkErrorCode,
} from "@/lib/channel-link-failures"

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

/** The outcome of a Slack sign-in started from Settings, from its return URL. */
type ChannelLinkResult =
  | { result: "linked" }
  | { result: "error"; error: ChannelLinkErrorCode }

interface SettingsDeepLink {
  section: SettingsSection
  linkResult?: ChannelLinkResult
}

function readChannelLinkResult(
  params: URLSearchParams
): ChannelLinkResult | undefined {
  const result = params.get("result")
  if (result === "linked") return { result }
  if (result !== "error") return undefined
  const error = params.get("error") ?? ""
  return { result, error: isChannelLinkErrorCode(error) ? error : "invalid" }
}

function readSettingsDeepLink(): SettingsDeepLink | null {
  const params = new URLSearchParams(window.location.search)
  const section = params.get("settings")
  if (!isSettingsSection(section)) return null
  if (section !== "linked-accounts") return { section }
  return { section, linkResult: readChannelLinkResult(params) }
}

function toastChannelLinkResult(linkResult: ChannelLinkResult) {
  if (linkResult.result === "linked") {
    toast({ title: "Slack account linked" })
    return
  }
  toast({
    title: "Couldn't link your Slack account",
    description: channelLinkFailure(linkResult.error).message,
    variant: "destructive",
  })
}

/**
 * Open Settings from `?settings=<section>` once `signedIn`, toasting a Slack
 * sign-in's result. Captured on mount, before any landing redirect drops it.
 */
export function useSettingsDeepLink(signedIn: boolean) {
  const { setOpen, setActiveSection } = useSettingsModal()
  const pending = useRef<SettingsDeepLink | null>(null)

  useEffect(() => {
    pending.current = readSettingsDeepLink()
  }, [])

  useEffect(() => {
    if (!signedIn || !pending.current) return
    const { section, linkResult } = pending.current
    pending.current = null
    // Strip only once signed in, so a sign-in redirect's return URL keeps it.
    const url = new URL(window.location.href)
    url.searchParams.delete("settings")
    if (linkResult) {
      url.searchParams.delete("result")
      url.searchParams.delete("error")
    }
    window.history.replaceState(window.history.state, "", url.toString())
    setActiveSection(section)
    setOpen(true)
    if (linkResult) toastChannelLinkResult(linkResult)
  }, [signedIn, setOpen, setActiveSection])
}
