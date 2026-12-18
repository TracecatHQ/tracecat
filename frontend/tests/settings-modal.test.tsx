/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import { SettingsModal } from "@/components/settings/settings-modal"
import type { SettingsSection } from "@/components/settings/settings-modal-context"

const mockSetOpen = jest.fn()
const mockSetActiveSection = jest.fn()
const mockLogout = jest.fn()

let mockOpen = true
let mockActiveSection: SettingsSection = "profile"
let mockChannelsPreview = false

jest.mock("@/components/settings/settings-modal-context", () => ({
  useSettingsModal: () => ({
    open: mockOpen,
    setOpen: mockSetOpen,
    activeSection: mockActiveSection,
    setActiveSection: mockSetActiveSection,
  }),
}))

jest.mock("@/components/settings/profile-settings", () => ({
  ProfileSettings: () => <div>Profile content</div>,
}))

jest.mock("@/components/ui/dialog", () => ({
  Dialog: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? <div>{children}</div> : null,
  DialogBody: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  DialogContent: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <div className={className}>{children}</div>,
  DialogDescription: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <p className={className}>{children}</p>,
  DialogTitle: ({
    children,
    className,
  }: {
    children: ReactNode
    className?: string
  }) => <h2 className={className}>{children}</h2>,
}))

jest.mock("@/components/ui/separator", () => ({
  Separator: () => <hr />,
}))

jest.mock("@/components/ui/tooltip", () => ({
  TooltipProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}))

jest.mock("@/components/settings/linked-accounts-settings", () => ({
  LinkedAccountsSettings: () => <div>Linked accounts content</div>,
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (entitlement: string) =>
      entitlement === "agent_channels_preview" && mockChannelsPreview,
  }),
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuthActions: () => ({
    logout: mockLogout,
  }),
}))

describe("SettingsModal navigation", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockOpen = true
    mockActiveSection = "profile"
    mockChannelsPreview = false
  })

  it("shows account sections only, with no workspace settings", () => {
    render(<SettingsModal />)

    expect(screen.getByRole("button", { name: "Profile" })).toBeInTheDocument()
    expect(screen.queryByText("Workspace")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "AI models" })
    ).not.toBeInTheDocument()
    expect(screen.getByText("Profile content")).toBeInTheDocument()
  })

  it("shows linked accounts only with the channels preview", () => {
    mockActiveSection = "linked-accounts"
    mockChannelsPreview = true
    render(<SettingsModal />)
    expect(
      screen.getByRole("button", { name: "Linked accounts" })
    ).toBeInTheDocument()
    expect(screen.getByText("Linked accounts content")).toBeInTheDocument()
  })

  it("falls back to profile for linked accounts without the channels preview", () => {
    mockActiveSection = "linked-accounts"
    render(<SettingsModal />)
    expect(
      screen.queryByRole("button", { name: "Linked accounts" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByText("Linked accounts content")
    ).not.toBeInTheDocument()
    expect(screen.getByText("Profile content")).toBeInTheDocument()
  })

  it("renders nothing while closed", () => {
    mockOpen = false

    render(<SettingsModal />)

    expect(screen.queryByText("Profile content")).not.toBeInTheDocument()
  })
})
