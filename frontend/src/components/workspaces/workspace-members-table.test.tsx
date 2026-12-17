import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { WorkspaceMember, WorkspaceRead } from "@/client"
import { WorkspaceMembersTable } from "@/components/workspaces/workspace-members-table"

let mockMembers: WorkspaceMember[] = []

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({
    members: mockMembers,
    membersLoading: false,
    membersError: null,
  }),
  useWorkspaceMutations: () => ({ removeMember: jest.fn() }),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => false,
}))

const workspace: WorkspaceRead = {
  id: "workspace-1",
  name: "Workspace",
  organization_id: "org-1",
}

beforeEach(() => {
  mockMembers = []
})

it.each([
  {
    status: "enrolled",
    mfa_enabled: true,
    badge: "MFA",
    details: "Security key enrolled",
  },
  {
    status: "not enrolled",
    mfa_enabled: false,
    badge: "No MFA",
    details: "Not set up",
  },
  {
    status: "unknown",
    mfa_enabled: null,
    badge: null,
    details: null,
  },
])("shows the $status MFA state on workspace members", async (testCase) => {
  const email = `${testCase.status.replaceAll(" ", "-")}@example.com`
  mockMembers = [
    {
      user_id: `user-${testCase.status}`,
      first_name: null,
      last_name: null,
      email,
      role_name: "Viewer",
      via_group: false,
      mfa_enabled: testCase.mfa_enabled,
    },
  ]
  const user = userEvent.setup()

  render(<WorkspaceMembersTable workspace={workspace} />)

  const row = screen.getByRole("button", { name: new RegExp(email) })
  if (testCase.badge) {
    expect(within(row).getByText(testCase.badge)).toBeInTheDocument()
  } else {
    expect(within(row).queryByText("MFA")).not.toBeInTheDocument()
    expect(within(row).queryByText("No MFA")).not.toBeInTheDocument()
  }

  await user.click(row)

  if (testCase.details) {
    expect(screen.getByText(testCase.details)).toBeInTheDocument()
  } else {
    expect(screen.queryByText("Security key enrolled")).not.toBeInTheDocument()
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument()
  }
})
