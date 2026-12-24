/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import { ScopeBreadcrumb } from "@/components/nav/scope-breadcrumb"

const mockSwitchOrganization = jest.fn()
const mockSetDefaultOrganization = jest.fn()
const mockSetDefaultWorkspace = jest.fn()

let mockActiveOrganization: { id: string; name: string } | undefined = {
  id: "org-1",
  name: "Acme Corp",
}
let mockOrganizations: { id: string; name: string }[] = [
  { id: "org-1", name: "Acme Corp" },
]
let mockWorkspaces: { id: string; name: string }[] = [
  { id: "ws-1", name: "Production" },
]
let mockActiveWorkspaceId = "ws-1"
let mockDefaultOrgId: string | null = null
let mockDefaultWorkspaces: Record<string, string> = {}

jest.mock("next/link", () => ({
  __esModule: true,
  default: ({
    children,
    href,
    ...props
  }: {
    children: ReactNode
    href: string
  }) => (
    <a href={href} {...props}>
      {children}
    </a>
  ),
}))

jest.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipContent: ({ children }: { children: ReactNode }) => (
    <span>{children}</span>
  ),
}))

jest.mock("@/components/ui/dropdown-menu", () => ({
  DropdownMenu: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DropdownMenuTrigger: ({ children }: { children: ReactNode }) => (
    <>{children}</>
  ),
  DropdownMenuContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DropdownMenuLabel: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DropdownMenuItem: ({
    asChild,
    children,
    onSelect,
    disabled,
    "aria-label": ariaLabel,
    "aria-pressed": ariaPressed,
  }: {
    asChild?: boolean
    children: ReactNode
    onSelect?: (event: { preventDefault: () => void }) => void
    disabled?: boolean
    "aria-label"?: string
    "aria-pressed"?: boolean
  }) => {
    if (asChild) {
      return <>{children}</>
    }
    return (
      <button
        type="button"
        disabled={disabled}
        aria-label={ariaLabel}
        aria-pressed={ariaPressed}
        onClick={() => onSelect?.({ preventDefault: () => {} })}
      >
        {children}
      </button>
    )
  },
}))

jest.mock("@/hooks/use-organization", () => ({
  useOrganization: () => ({ organization: mockActiveOrganization }),
  useOrganizationMemberships: () => ({ organizations: mockOrganizations }),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: mockWorkspaces.find((ws) => ws.id === mockActiveWorkspaceId),
  }),
}))

jest.mock("@/lib/hooks", () => ({
  useWorkspaceManager: () => ({ workspaces: mockWorkspaces }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => mockActiveWorkspaceId,
}))

jest.mock("@/lib/organization-navigation", () => ({
  switchOrganization: (orgId: string) => mockSwitchOrganization(orgId),
}))

jest.mock("@/hooks/use-user-defaults", () => ({
  useUserDefaults: () => ({
    defaultOrganizationId: mockDefaultOrgId,
    getPinnedWorkspaceId: (orgId: string | undefined) =>
      orgId ? (mockDefaultWorkspaces[orgId] ?? null) : null,
    setDefaultOrganization: (orgId: string | null, activeOrgId?: string) =>
      mockSetDefaultOrganization(orgId, activeOrgId),
    setDefaultWorkspace: (orgId: string, wsId: string | null) =>
      mockSetDefaultWorkspace(orgId, wsId),
    isUpdating: false,
  }),
}))

describe("ScopeBreadcrumb", () => {
  beforeEach(() => {
    mockSwitchOrganization.mockReset()
    mockSetDefaultOrganization.mockReset()
    mockSetDefaultWorkspace.mockReset()
    mockActiveOrganization = { id: "org-1", name: "Acme Corp" }
    mockOrganizations = [{ id: "org-1", name: "Acme Corp" }]
    mockWorkspaces = [{ id: "ws-1", name: "Production" }]
    mockActiveWorkspaceId = "ws-1"
    mockDefaultOrgId = null
    mockDefaultWorkspaces = {}
  })

  it("renders static text when the user has only one org and one workspace", () => {
    render(
      <ScopeBreadcrumb
        scope={[
          { kind: "organization", label: "Acme Corp" },
          { kind: "workspace", label: "Production" },
        ]}
        crumbs={[{ label: "Cases" }]}
      />
    )

    expect(screen.getByText("Acme Corp")).toBeInTheDocument()
    expect(screen.getByText("Production")).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /Switch organization/i })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /Switch workspace/i })
    ).not.toBeInTheDocument()
  })

  it("renders org and workspace dropdown switchers with pin controls when multiple exist", async () => {
    const user = userEvent.setup()
    mockOrganizations = [
      { id: "org-1", name: "Acme Corp" },
      { id: "org-2", name: "Beta Sec" },
    ]
    mockWorkspaces = [
      { id: "ws-1", name: "Production" },
      { id: "ws-2", name: "Staging" },
    ]
    mockDefaultOrgId = "org-1"
    mockDefaultWorkspaces = { "org-1": "ws-2" }

    render(
      <ScopeBreadcrumb
        scope={[
          { kind: "organization", label: "Acme Corp" },
          { kind: "workspace", label: "Production" },
        ]}
        crumbs={[{ label: "Cases" }]}
      />
    )

    expect(
      screen.getByRole("button", { name: "Switch organization (Acme Corp)" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Switch workspace (Production)" })
    ).toBeInTheDocument()

    // Switch org
    await user.click(screen.getByRole("button", { name: "BS Beta Sec" }))
    expect(mockSwitchOrganization).toHaveBeenCalledWith("org-2")

    // Unpin pinned org and pin another org
    await user.click(
      screen.getByRole("button", {
        name: "Unpin Acme Corp as default organization",
      })
    )
    expect(mockSetDefaultOrganization).toHaveBeenCalledWith(null, "org-1")

    await user.click(
      screen.getByRole("button", {
        name: "Pin Beta Sec as default organization",
      })
    )
    expect(mockSetDefaultOrganization).toHaveBeenCalledWith("org-2", "org-1")

    // Workspace link and pin/unpin
    const stagingLink = screen.getByRole("link", { name: /Staging/i })
    expect(stagingLink).toHaveAttribute("href", "/workspaces/ws-2")

    await user.click(
      screen.getByRole("button", {
        name: "Unpin Staging as default workspace",
      })
    )
    expect(mockSetDefaultWorkspace).toHaveBeenCalledWith("org-1", null)

    await user.click(
      screen.getByRole("button", {
        name: "Pin Production as default workspace",
      })
    )
    expect(mockSetDefaultWorkspace).toHaveBeenCalledWith("org-1", "ws-1")
  })
})
