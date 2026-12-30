import { render, renderHook, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  type WorkspaceAssignee,
  workspacesListWorkspaceAssignees,
  workspacesListWorkspaceMembers,
} from "@/client"
import { CasesHeader } from "@/components/cases/cases-header"
import { useWorkspaceAssignees } from "@/hooks/use-workspace"
import { DEFAULT_DATE_FILTER } from "@/lib/case-query"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  workspacesListWorkspaceAssignees: jest.fn(),
  workspacesListWorkspaceMembers: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

const mockedListAssignees =
  workspacesListWorkspaceAssignees as jest.MockedFunction<
    typeof workspacesListWorkspaceAssignees
  >
const mockedListMembers = workspacesListWorkspaceMembers as jest.MockedFunction<
  typeof workspacesListWorkspaceMembers
>

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
}

describe("useWorkspaceAssignees", () => {
  beforeEach(() => {
    jest.clearAllMocks()
  })

  it("reads the assignable users endpoint instead of workspace members", async () => {
    const orgAdmin: WorkspaceAssignee = {
      user_id: "org-admin-1",
      first_name: "Alice",
      last_name: "Admin",
      email: "alice-admin@example.com",
    }
    mockedListAssignees.mockResolvedValue([orgAdmin])

    const { result } = renderHook(() => useWorkspaceAssignees("ws-1"), {
      wrapper: createWrapper(),
    })

    await waitFor(() => expect(result.current.assignees).toEqual([orgAdmin]))
    expect(mockedListAssignees).toHaveBeenCalledWith({ workspaceId: "ws-1" })
    expect(mockedListMembers).not.toHaveBeenCalled()
  })
})

describe("CasesHeader assignee filter chip", () => {
  it("displays an org admin assignee email instead of an empty value", () => {
    const assignees: WorkspaceAssignee[] = [
      {
        user_id: "org-admin-1",
        first_name: "Alice",
        last_name: "Admin",
        email: "alice-admin@example.com",
      },
    ]

    render(
      <CasesHeader
        searchMode="full_text"
        onSearchModeChange={jest.fn()}
        searchQuery=""
        appliedSearchQuery=""
        effectiveHierarchy="all"
        isSearchPending={false}
        onSearchChange={jest.fn()}
        sortBy={{ field: "created_at", direction: "desc" }}
        onSortByChange={jest.fn()}
        statusFilter={[]}
        onStatusChange={jest.fn()}
        statusMode="include"
        onStatusModeChange={jest.fn()}
        priorityFilter={[]}
        onPriorityChange={jest.fn()}
        priorityMode="include"
        onPriorityModeChange={jest.fn()}
        severityFilter={[]}
        onSeverityChange={jest.fn()}
        severityMode="include"
        onSeverityModeChange={jest.fn()}
        assigneeFilter={["org-admin-1"]}
        onAssigneeChange={jest.fn()}
        assigneeMode="include"
        onAssigneeModeChange={jest.fn()}
        tagFilter={[]}
        onTagChange={jest.fn()}
        tagMode="include"
        onTagModeChange={jest.fn()}
        updatedAfter={DEFAULT_DATE_FILTER}
        onUpdatedAfterChange={jest.fn()}
        createdAfter={DEFAULT_DATE_FILTER}
        onCreatedAfterChange={jest.fn()}
        includeSubCases={false}
        onIncludeSubCasesChange={jest.fn()}
        members={assignees}
        dropdownFilters={{}}
        onDropdownFilterChange={jest.fn()}
        onDropdownModeChange={jest.fn()}
        onDropdownSortDirectionChange={jest.fn()}
        layout="columns"
        onLayoutChange={jest.fn()}
        visibleColumnIds={[]}
        onToggleColumn={jest.fn()}
      />
    )

    expect(screen.getByText("alice-admin@example.com")).toBeInTheDocument()
  })
})
