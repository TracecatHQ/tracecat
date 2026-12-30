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

  it("loads all pages of assignable users sequentially with limit 200", async () => {
    const first: WorkspaceAssignee = {
      user_id: "org-admin-1",
      first_name: "Alice",
      last_name: "Admin",
      email: "alice-admin@example.com",
    }
    const second: WorkspaceAssignee = {
      user_id: "member-1",
      first_name: "Bob",
      last_name: "Member",
      email: "bob@example.com",
    }
    mockedListAssignees
      .mockResolvedValueOnce({
        items: [first],
        next_cursor: "cursor-page-2",
        prev_cursor: null,
        has_more: true,
        has_previous: false,
      })
      .mockResolvedValueOnce({
        items: [second],
        next_cursor: null,
        prev_cursor: "cursor-page-1",
        has_more: false,
        has_previous: true,
      })

    const { result } = renderHook(() => useWorkspaceAssignees("ws-1"), {
      wrapper: createWrapper(),
    })

    await waitFor(() =>
      expect(result.current.assignees).toEqual([first, second])
    )
    expect(mockedListAssignees).toHaveBeenNthCalledWith(1, {
      workspaceId: "ws-1",
      limit: 200,
      cursor: undefined,
    })
    expect(mockedListAssignees).toHaveBeenNthCalledWith(2, {
      workspaceId: "ws-1",
      limit: 200,
      cursor: "cursor-page-2",
    })
    expect(mockedListMembers).not.toHaveBeenCalled()
  })
})

function renderHeader(props: {
  assigneeFilter: string[]
  members: WorkspaceAssignee[]
  fallbackAssignees?: WorkspaceAssignee[]
}) {
  return render(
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
      assigneeFilter={props.assigneeFilter}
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
      members={props.members}
      fallbackAssignees={props.fallbackAssignees}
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
}

describe("CasesHeader assignee filter chip", () => {
  it("displays an org admin assignee email instead of an empty value", () => {
    renderHeader({
      assigneeFilter: ["org-admin-1"],
      members: [
        {
          user_id: "org-admin-1",
          first_name: "Alice",
          last_name: "Admin",
          email: "alice-admin@example.com",
        },
      ],
    })

    expect(screen.getByText("alice-admin@example.com")).toBeInTheDocument()
  })

  it("still displays a deactivated assignee email in an active filter chip", () => {
    renderHeader({
      assigneeFilter: ["deactivated-1"],
      members: [
        {
          user_id: "active-1",
          first_name: "Alice",
          last_name: "Active",
          email: "alice@example.com",
        },
      ],
      fallbackAssignees: [
        {
          user_id: "deactivated-1",
          first_name: "Former",
          last_name: "Analyst",
          email: "former@example.com",
        },
      ],
    })

    expect(screen.getByText("former@example.com")).toBeInTheDocument()
  })
})
