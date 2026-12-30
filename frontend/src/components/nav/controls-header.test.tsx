import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ControlsHeader } from "@/components/nav/controls-header"
import { QueryClient, QueryClientProvider } from "@/lib/query"

let scopes = new Set<string>()
let mockPathname = "/workspaces/workspace-1/forms"
let mockVerdictRequired = false
const mockBulkUpdate = jest.fn()

jest.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
  CodeBlockCopyButton: () => null,
}))

jest.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
  useRouter: () => ({ push: jest.fn() }),
  useSearchParams: () => new URLSearchParams(),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes.has(scope),
}))
jest.mock("@/hooks/use-forms-access", () => ({
  useFormsAccess: () => "enabled",
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/components/ui/sidebar", () => ({
  SidebarTrigger: () => null,
}))
jest.mock("@/components/workspace-sync/resource-sync-actions", () => ({
  WorkspaceResourceSyncActions: () => null,
}))
jest.mock("@/components/forms/forms-dashboard", () => ({
  CreateFormDialog: () => null,
}))
// Other pages' header actions pull in the ESM-only editor.
jest.mock("@/components/tiptap-templates/simple/simple-editor", () => ({
  SimpleEditor: () => null,
}))
jest.mock("@/components/nav/scope-breadcrumb", () => ({
  ...jest.requireActual("@/components/nav/scope-breadcrumb"),
  useWorkspaceBreadcrumbScope: () => ["Org", "Workspace"],
}))
jest.mock("@/components/cases/case-selection-context", () => ({
  useCaseSelection: () => ({
    selectedCount: 2,
    selectedCaseIds: ["case-1", "case-2"],
    bulkUpdateSelectedCases: mockBulkUpdate,
  }),
}))
jest.mock("@/components/cases/case-sub-cases", () => ({
  CasePickerDialog: () => null,
}))
jest.mock("@/components/cases/case-create-dialog", () => ({
  CreateCaseDialog: () => null,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: () => true }),
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: {
      settings: {
        case_closure_required_properties: mockVerdictRequired
          ? ["verdict"]
          : [],
      },
    },
  }),
  useWorkspaceAssignees: () => ({ assignees: [], assigneesLoading: false }),
  useWorkspaceMembers: () => ({ members: [] }),
}))
jest.mock("@/hooks/use-case-views", () => ({
  useCaseView: () => ({}),
}))
jest.mock("@/lib/hooks", () => ({
  ...jest.requireActual("@/lib/hooks"),
  useCaseDropdownDefinitions: () => ({ dropdownDefinitions: [] }),
  useCaseFields: () => ({ caseFields: [] }),
  useCaseTagCatalog: () => ({ caseTags: [] }),
}))

describe("ControlsHeader on the forms list", () => {
  it.each([
    [["form:create", "workflow:read"], true],
    // The Create form dialog picks from the workflow list.
    [["form:create"], false],
    [["workflow:read"], false],
  ])("with %j offers Create form: %p", (granted, shown) => {
    scopes = new Set(granted)

    render(<ControlsHeader />)

    expect(screen.getByText("Forms")).toBeInTheDocument()
    expect(Boolean(screen.queryByRole("button", { name: "Create form" }))).toBe(
      shown
    )
  })
})

describe("ControlsHeader on the cases list", () => {
  beforeEach(() => {
    mockPathname = "/workspaces/workspace-1/cases"
    mockBulkUpdate.mockReset()
  })

  afterEach(() => {
    mockPathname = "/workspaces/workspace-1/forms"
  })

  it.each([true, false])(
    "starts a bulk closure with Verdict required: %p",
    async (verdictRequired) => {
      mockVerdictRequired = verdictRequired
      const user = userEvent.setup()
      render(
        <QueryClientProvider client={new QueryClient()}>
          <ControlsHeader />
        </QueryClientProvider>
      )

      await user.click(screen.getByRole("button", { name: "Actions" }))
      await user.click(
        await screen.findByRole("option", { name: "Status: Closed" })
      )

      const options = {
        successTitle: "Status set to Closed",
        successDescription: "Applied to 2 cases.",
      }
      if (!verdictRequired) {
        expect(mockBulkUpdate).toHaveBeenCalledWith(
          { status: "closed" },
          options
        )
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
        return
      }

      expect(mockBulkUpdate).not.toHaveBeenCalled()
      const dialog = within(await screen.findByRole("dialog"))
      expect(dialog.getByText(/replace existing values/i)).toBeInTheDocument()
      const submit = dialog.getByRole("button", { name: "Close case" })
      expect(submit).toBeDisabled()
      const verdict = dialog.getByRole("combobox", { name: /verdict/i })
      expect(verdict).toHaveTextContent("No verdict")
      verdict.focus()
      await user.keyboard("{Enter}")
      await user.click(screen.getByRole("option", { name: "Benign" }))
      await user.click(submit)

      expect(mockBulkUpdate).toHaveBeenCalledWith(
        {
          status: "closed",
          verdict: "benign",
          fields: {},
          dropdown_values: [],
        },
        options
      )
    }
  )
})

describe("ControlsHeader on workspace settings pages", () => {
  it("labels the workspace general page Details", () => {
    mockPathname = "/workspaces/workspace-1/general"

    render(<ControlsHeader />)

    expect(screen.getByText("Details")).toBeInTheDocument()
    expect(screen.getByText("Settings")).toBeInTheDocument()
  })

  it("labels workspace workflow settings under Settings", () => {
    mockPathname = "/workspaces/workspace-1/general/workflows"

    render(<ControlsHeader />)

    expect(screen.getByText("Workflows")).toBeInTheDocument()
    expect(screen.getByText("Settings")).toBeInTheDocument()
  })
})

describe("ControlsHeader on response pages", () => {
  it("renders Response runs as a top-level Monitor breadcrumb without Cases", () => {
    mockPathname = "/workspaces/workspace-1/response-runs"
    scopes = new Set(["case:read", "workflow:read"])

    render(<ControlsHeader />)

    expect(screen.getByText("Response runs")).toBeInTheDocument()
    expect(screen.queryByText("Cases")).not.toBeInTheDocument()
  })

  it("renders Response actions as a top-level Automate breadcrumb without Cases", () => {
    mockPathname = "/workspaces/workspace-1/response-actions"
    scopes = new Set(["case:read"])

    render(<ControlsHeader />)

    expect(screen.getByText("Response actions")).toBeInTheDocument()
    expect(screen.queryByText("Cases")).not.toBeInTheDocument()
  })
})
