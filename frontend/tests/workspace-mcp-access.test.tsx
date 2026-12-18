/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import type { MCPAccessUserRead, MCPPersonalAccessTokenRead } from "@/client"
import { WorkspaceMcpAccess } from "@/components/organization/workspace-mcp-access"

jest.mock("@/components/copy-button", () => ({
  CopyButton: () => <button type="button">Copy</button>,
}))

jest.mock("@/components/ui/dialog", () => ({
  Dialog: ({
    open,
    children,
  }: {
    open: boolean
    onOpenChange?: (open: boolean) => void
    children: ReactNode
  }) => (open ? <div>{children}</div> : null),
  DialogBody: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  DialogContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogDescription: ({ children }: { children: ReactNode }) => (
    <p>{children}</p>
  ),
  DialogFooter: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogHeader: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogTitle: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
}))

jest.mock("@/components/ui/alert-dialog", () => ({
  AlertDialog: ({
    open,
    children,
  }: {
    open: boolean
    onOpenChange?: (open: boolean) => void
    children: ReactNode
  }) => (open ? <div>{children}</div> : null),
  AlertDialogAction: ({
    children,
    onClick,
  }: {
    children: ReactNode
    disabled?: boolean
    onClick?: () => void
  }) => (
    <button type="button" onClick={onClick}>
      {children}
    </button>
  ),
  AlertDialogCancel: ({ children }: { children: ReactNode }) => (
    <button type="button">{children}</button>
  ),
  AlertDialogContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  AlertDialogDescription: ({ children }: { children: ReactNode }) => (
    <p>{children}</p>
  ),
  AlertDialogFooter: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  AlertDialogHeader: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  AlertDialogTitle: ({ children }: { children: ReactNode }) => (
    <h2>{children}</h2>
  ),
}))

jest.mock("@/components/ui/tooltip", () => ({
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipContent: ({ children }: { children: ReactNode }) => <>{children}</>,
  TooltipTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

const mockUseScopeCheck = jest.fn<boolean, [string]>()
const mockUseWorkspaceMcpAccess = jest.fn()
const mockRevokeToken = jest.fn<Promise<void>, [string]>()

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/ws-1/mcp",
  useRouter: () => ({ replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams(),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockUseScopeCheck(scope),
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-admin" } }),
}))

jest.mock("@/hooks/use-mcp-access", () => ({
  useWorkspaceMcpAccess: (workspaceId: string, filters: unknown) =>
    mockUseWorkspaceMcpAccess(workspaceId, filters),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

function createToken(
  overrides: Partial<MCPPersonalAccessTokenRead> = {}
): MCPPersonalAccessTokenRead {
  return {
    id: "token-1",
    user_id: "user-other",
    organization_id: "org-1",
    workspace_id: "ws-1",
    name: "Laptop token",
    key_id: "key-id-1",
    preview: "tc_mcp_...1234",
    expires_at: null,
    last_used_at: null,
    revoked_at: null,
    created_by: "user-other",
    revoked_by: null,
    created_at: "2024-01-01T00:00:00Z",
    updated_at: "2024-01-01T00:00:00Z",
    ...overrides,
  }
}

const OTHER_USER: MCPAccessUserRead = {
  user_id: "user-other",
  email: "bob.builder@example.com",
  is_active: true,
  last_connected_at: "2024-03-01T00:00:00Z",
  tokens: [createToken()],
  oauth_clients: [
    {
      client_id: "oauth-client-1",
      client_name: "Example OAuth app",
      first_seen_at: "2024-02-01T00:00:00Z",
      last_seen_at: "2024-03-01T00:00:00Z",
      is_active: true,
    },
  ],
  connections: [
    {
      id: "connection-1",
      credential_type: "mcp_token",
      credential_id: "key-id-1",
      client_name: "codex",
      client_version: "1.2.3",
      ip_address: "203.0.113.7",
      first_seen_at: "2024-02-01T00:00:00Z",
      last_seen_at: "2024-03-01T00:00:00Z",
    },
    {
      id: "connection-2",
      credential_type: "oauth_client",
      credential_id: "oauth-client-1",
      credential_name: "Example OAuth app",
      client_name: null,
      ip_address: null,
      first_seen_at: "2024-02-01T00:00:00Z",
      last_seen_at: "2024-02-02T00:00:00Z",
    },
  ],
}

function mockAccess(users: MCPAccessUserRead[]) {
  mockUseWorkspaceMcpAccess.mockReturnValue({
    users,
    isLoading: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: jest.fn(),
    createToken: jest.fn(),
    createPending: false,
    revokeToken: mockRevokeToken,
    revokePending: false,
  })
}

beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, "hasPointerCapture", {
    configurable: true,
    value: () => false,
  })
  Object.defineProperty(HTMLElement.prototype, "releasePointerCapture", {
    configurable: true,
    value: () => undefined,
  })
})

describe("WorkspaceMcpAccess", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockUseScopeCheck.mockReturnValue(true)
    mockRevokeToken.mockResolvedValue(undefined)
    mockAccess([OTHER_USER])
  })

  it("requests active access by default and applies status and credential filters", () => {
    render(<WorkspaceMcpAccess />)

    expect(mockUseWorkspaceMcpAccess).toHaveBeenLastCalledWith("ws-1", {
      status: "active",
      credentialType: undefined,
    })

    // Add Auth = OAuth via the Case-style filter menu and remove the default Status chip.
    fireEvent.click(screen.getByRole("button", { name: "Add filter" }))
    fireEvent.click(screen.getByText("Auth"))
    fireEvent.click(screen.getByRole("option", { name: "OAuth" }))
    fireEvent.click(
      screen.getByRole("button", { name: "Remove status filter" })
    )

    expect(mockUseWorkspaceMcpAccess).toHaveBeenLastCalledWith("ws-1", {
      status: undefined,
      credentialType: "oauth_client",
    })
  })

  it("shows one row per user by full email and expands into connections and API tokens", () => {
    render(<WorkspaceMcpAccess />)

    expect(screen.getByText("bob.builder@example.com")).toBeInTheDocument()
    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()
    expect(screen.queryByText("Credentials")).not.toBeInTheDocument()
    expect(screen.getByTitle(/MCP API tokens/)).toBeInTheDocument()
    expect(screen.getByTitle(/connections/)).toBeInTheDocument()
    expect(screen.getByText(/Last connected /)).toBeInTheDocument()
    expect(screen.queryByText("codex")).not.toBeInTheDocument()

    fireEvent.click(
      screen.getByRole("button", { name: /bob\.builder@example\.com/ })
    )

    expect(screen.getByText("codex")).toBeInTheDocument()
    expect(screen.getByText("203.0.113.7")).toBeInTheDocument()
    expect(screen.getByText("Unknown client")).toBeInTheDocument()
    // The token name appears in its own table and as a connection credential.
    expect(screen.getAllByText("Laptop token")).toHaveLength(2)
    expect(
      screen.getByText("OAuth", { selector: "td span" })
    ).toBeInTheDocument()
    expect(screen.queryByText("OAuth clients")).not.toBeInTheDocument()
  })

  it("lets a workspace admin revoke another user's token", async () => {
    render(<WorkspaceMcpAccess />)
    fireEvent.click(
      screen.getByRole("button", { name: /bob\.builder@example\.com/ })
    )

    fireEvent.contextMenu(screen.getByRole("cell", { name: "tc_mcp_...1234" }))
    fireEvent.click(screen.getByRole("menuitem", { name: "Revoke MCP token" }))
    fireEvent.click(screen.getByRole("button", { name: "Revoke token" }))

    await waitFor(() => {
      expect(mockRevokeToken).toHaveBeenCalledWith("token-1")
    })
  })

  it("disables revoking another user's token without workspace:update", () => {
    mockUseScopeCheck.mockReturnValue(false)
    render(<WorkspaceMcpAccess />)
    fireEvent.click(
      screen.getByRole("button", { name: /bob\.builder@example\.com/ })
    )

    fireEvent.contextMenu(screen.getByRole("cell", { name: "tc_mcp_...1234" }))
    expect(
      screen.getByRole("menuitem", { name: "Revoke MCP token" })
    ).toHaveAttribute("aria-disabled", "true")
  })
})
