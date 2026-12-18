"use client"

import {
  BellIcon,
  Link2,
  LogOut,
  Palette,
  ShieldCheck,
  UserIcon,
} from "lucide-react"
import { AppearanceSettings } from "@/components/settings/appearance-settings"
import { LinkedAccountsSettings } from "@/components/settings/linked-accounts-settings"
import { NotificationSettings } from "@/components/settings/notification-settings"
import { ProfileSettings } from "@/components/settings/profile-settings"
import { SecuritySettings } from "@/components/settings/security-settings"
import {
  type SettingsSection,
  useSettingsModal,
} from "@/components/settings/settings-modal-context"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import { Separator } from "@/components/ui/separator"
import { TooltipProvider } from "@/components/ui/tooltip"
import { useAuthActions } from "@/hooks/use-auth"
import { useEntitlements } from "@/hooks/use-entitlements"
import { cn } from "@/lib/utils"

interface NavItemProps {
  icon: React.ElementType
  label: string
  section: SettingsSection
  activeSection: SettingsSection
  onSelect: (section: SettingsSection) => void
}

function NavItem({
  icon: Icon,
  label,
  section,
  activeSection,
  onSelect,
}: NavItemProps) {
  const isActive = activeSection === section
  return (
    <button
      type="button"
      className={cn(
        "flex items-center gap-2 rounded-md px-2 py-1.5 text-sm font-medium",
        isActive
          ? "bg-muted"
          : "text-muted-foreground hover:bg-muted hover:text-foreground"
      )}
      onClick={() => onSelect(section)}
    >
      <Icon className="size-4" />
      {label}
    </button>
  )
}

function SettingsModalContent() {
  const { setOpen, activeSection, setActiveSection } = useSettingsModal()
  const { logout } = useAuthActions()

  const { hasEntitlement } = useEntitlements()
  const showLinkedAccounts = hasEntitlement("agent_channels_preview")
  const displayedSection =
    activeSection !== "linked-accounts" || showLinkedAccounts
      ? activeSection
      : "profile"

  function renderSection() {
    if (displayedSection === "profile") {
      return <ProfileSettings />
    }
    if (displayedSection === "appearance") {
      return <AppearanceSettings />
    }
    if (displayedSection === "security") {
      return <SecuritySettings />
    }
    if (displayedSection === "notifications") {
      return <NotificationSettings />
    }
    if (displayedSection === "linked-accounts") {
      return <LinkedAccountsSettings />
    }
    return null
  }

  return (
    <DialogContent
      className="h-[720px] max-w-[1080px] grid-rows-[100%] gap-0 overflow-hidden p-0"
      onEscapeKeyDown={(event) => {
        if (
          event.target instanceof HTMLElement &&
          event.target.hasAttribute("data-auto-save-draft")
        ) {
          event.preventDefault()
        }
      }}
    >
      <TooltipProvider>
        <DialogTitle className="sr-only">Settings</DialogTitle>
        <DialogDescription className="sr-only">
          Manage your account settings
        </DialogDescription>
        {/* `min-w-0` keeps unbreakable content from widening the dialog's
            implicit grid track past its max-width. */}
        <div className="flex h-full min-w-0">
          {/* Left nav panel */}
          <div className="flex w-[200px] shrink-0 flex-col border-r">
            <div className="flex flex-col gap-1 p-3">
              <span className="px-2 py-1 text-xs font-medium text-muted-foreground">
                Account
              </span>
              <NavItem
                icon={UserIcon}
                label="Profile"
                section="profile"
                activeSection={displayedSection}
                onSelect={setActiveSection}
              />
              <NavItem
                icon={Palette}
                label="Appearance"
                section="appearance"
                activeSection={displayedSection}
                onSelect={setActiveSection}
              />
              <NavItem
                icon={ShieldCheck}
                label="Security"
                section="security"
                activeSection={displayedSection}
                onSelect={setActiveSection}
              />
              <NavItem
                icon={BellIcon}
                label="Notifications"
                section="notifications"
                activeSection={displayedSection}
                onSelect={setActiveSection}
              />
              {showLinkedAccounts && (
                <NavItem
                  icon={Link2}
                  label="Linked accounts"
                  section="linked-accounts"
                  activeSection={displayedSection}
                  onSelect={setActiveSection}
                />
              )}
            </div>
            <div className="mt-auto p-3">
              <Separator className="mb-3" />
              <button
                type="button"
                className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-sm text-muted-foreground hover:bg-muted hover:text-foreground"
                onClick={() => {
                  setOpen(false)
                  logout()
                }}
              >
                <LogOut className="size-4" />
                Sign out
              </button>
            </div>
          </div>

          {/* Right content panel */}
          <div className="flex min-w-0 flex-1 flex-col gap-6 overflow-x-hidden overflow-y-auto p-8">
            {renderSection()}
          </div>
        </div>
      </TooltipProvider>
    </DialogContent>
  )
}

export function SettingsModal() {
  const { open, setOpen } = useSettingsModal()

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      {open ? <SettingsModalContent /> : null}
    </Dialog>
  )
}
