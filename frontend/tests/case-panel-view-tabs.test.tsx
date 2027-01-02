/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import { CasePanelView } from "@/components/cases/case-panel-view"
import { TooltipProvider } from "@/components/ui/tooltip"
import { useCaseDurations } from "@/hooks/use-case-durations"
import { useEntitlements } from "@/hooks/use-entitlements"
import {
  useCaseDropdownDefinitions,
  useCaseDurationDefinitions,
  useCaseFields,
  useCaseTasks,
  useGetCase,
  useSetCaseDropdownValue,
  useUpdateCase,
} from "@/lib/hooks"

const mockReplace = jest.fn()
let searchParamsValue = new URLSearchParams()

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mockReplace }),
  useSearchParams: () => searchParamsValue,
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: jest.fn(),
}))

let workspaceSettings: { case_comment_tabs?: string[] | null } = {}

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceAssignees: () => ({ assignees: [] }),
  useWorkspaceMembers: () => ({ members: [] }),
  useWorkspaceDetails: () => ({ workspace: { settings: workspaceSettings } }),
}))

// Keep the details rail undocked so the view renders its narrow layout.
jest.mock("@/hooks/use-is-at-least-width", () => ({
  useIsAtLeastWidth: () => false,
}))

jest.mock("@/components/cases/case-triage-confidence", () => ({
  CaseTriageConfidence: () => null,
}))

jest.mock("@/components/cases/case-triage-sidebar-group", () => ({
  CaseTriageSidebarGroup: () => null,
}))

jest.mock("@/hooks/use-case-durations", () => ({
  useCaseDurations: jest.fn(),
}))

jest.mock("@/lib/hooks", () => ({
  useCaseDropdownDefinitions: jest.fn(),
  useCaseDurationDefinitions: jest.fn(),
  useCaseFields: jest.fn(),
  useCaseTasks: jest.fn(),
  useGetCase: jest.fn(),
  useSetCaseDropdownValue: jest.fn(),
  useUpdateCase: jest.fn(),
}))

// The active panel's key is the only thing these tests assert about content.
jest.mock("@/components/cases/case-panel-content", () => ({
  CasePanelContent: ({ panel }: { panel: string }) => (
    <div data-testid="panel-content">{panel}</div>
  ),
}))

// Heavy children with their own test coverage; stubbed to keep this suite on
// the view's switching behavior.
jest.mock("@/components/cases/case-panel-summary", () => ({
  CasePanelSummary: () => <div />,
}))
jest.mock("@/components/cases/case-version-history", () => ({
  CaseVersionHistory: () => <div />,
}))
jest.mock("@/components/cases/case-comments-section", () => ({
  CommentSection: () => <div data-testid="inline-comments" />,
}))
jest.mock("@/components/cases/case-panel-selectors", () => ({
  AssigneeSelect: () => <div />,
  CaseDropdownSelect: () => <div />,
  PrioritySelect: () => <div />,
  SeveritySelect: () => <div />,
  VerdictSelect: () => <div />,
  StatusSelect: () => <div />,
}))
jest.mock("@/components/cases/case-panel-fields-group", () => ({
  CasePanelFieldsGroup: () => <div data-testid="sidebar-fields-group" />,
}))
jest.mock("@/components/cases/case-panel-tasks-group", () => ({
  CasePanelTasksGroup: ({ onOpenTasksTab }: { onOpenTasksTab: () => void }) => (
    <div data-testid="sidebar-tasks-group">
      <button type="button" onClick={onOpenTasksTab}>
        Open tasks
      </button>
    </div>
  ),
}))
jest.mock("@/components/cases/case-workflow-trigger", () => ({
  CaseWorkflowTrigger: () => <div />,
}))
jest.mock("@/components/cases/case-tag-picker", () => ({
  CaseTagPicker: () => <div />,
}))
jest.mock("@/components/cases/case-closure-dialog", () => ({
  CaseClosureDialog: () => <div />,
}))

const mockUseEntitlements = useEntitlements as jest.MockedFunction<
  typeof useEntitlements
>
const mockUseGetCase = useGetCase as jest.MockedFunction<typeof useGetCase>
const mockUseCaseTasks = useCaseTasks as jest.MockedFunction<
  typeof useCaseTasks
>
const mockUseCaseFields = useCaseFields as jest.MockedFunction<
  typeof useCaseFields
>
const mockUseCaseDropdownDefinitions =
  useCaseDropdownDefinitions as jest.MockedFunction<
    typeof useCaseDropdownDefinitions
  >
const mockUseUpdateCase = useUpdateCase as jest.MockedFunction<
  typeof useUpdateCase
>
const mockUseSetCaseDropdownValue =
  useSetCaseDropdownValue as jest.MockedFunction<typeof useSetCaseDropdownValue>
const mockUseCaseDurations = useCaseDurations as jest.MockedFunction<
  typeof useCaseDurations
>
const mockUseCaseDurationDefinitions =
  useCaseDurationDefinitions as jest.MockedFunction<
    typeof useCaseDurationDefinitions
  >

function mockEntitlements(keys: string[], isLoading = false) {
  mockUseEntitlements.mockReturnValue({
    hasEntitlement: jest.fn().mockImplementation((key) => keys.includes(key)),
    isLoading,
    hasEntitlementData: !isLoading,
  })
}

const caseData = {
  id: "case-1",
  short_id: "CASE-0001",
  summary: "A case",
  status: "new",
  priority: "medium",
  severity: "low",
  assignee: null,
  fields: [],
  dropdown_values: [],
  tags: [],
  payload: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as unknown as NonNullable<ReturnType<typeof useGetCase>["caseData"]>

function renderView() {
  render(
    <TooltipProvider>
      <CasePanelView caseId="case-1" />
    </TooltipProvider>
  )
}

describe("CasePanelView tabs", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    searchParamsValue = new URLSearchParams()
    workspaceSettings = {}
    mockUseGetCase.mockReturnValue({
      caseData,
      caseDataIsLoading: false,
      caseDataError: null,
    } as unknown as ReturnType<typeof useGetCase>)
    mockUseCaseTasks.mockReturnValue({
      caseTasks: undefined,
    } as unknown as ReturnType<typeof useCaseTasks>)
    mockUseCaseFields.mockReturnValue({
      caseFields: [],
    } as unknown as ReturnType<typeof useCaseFields>)
    mockUseCaseDropdownDefinitions.mockReturnValue({
      dropdownDefinitions: [],
    } as unknown as ReturnType<typeof useCaseDropdownDefinitions>)
    mockUseUpdateCase.mockReturnValue({
      updateCase: jest.fn(),
    } as unknown as ReturnType<typeof useUpdateCase>)
    mockUseSetCaseDropdownValue.mockReturnValue(
      jest.fn() as unknown as ReturnType<typeof useSetCaseDropdownValue>
    )
    mockUseCaseDurations.mockReturnValue(
      {} as unknown as ReturnType<typeof useCaseDurations>
    )
    mockUseCaseDurationDefinitions.mockReturnValue(
      {} as unknown as ReturnType<typeof useCaseDurationDefinitions>
    )
  })

  it.each([
    ["Tasks", "tasks"],
    ["Sub-cases", "sub-cases"],
  ])("switches to the %s panel without case_addons", (name, panel) => {
    mockEntitlements([])
    renderView()

    fireEvent.click(screen.getByRole("tab", { name }))

    expect(mockReplace).toHaveBeenCalledWith(
      `/workspaces/ws-1/cases/case-1?tab=${panel}`,
      { scroll: false }
    )
  })

  it.each(["comments", "tasks", "sub-cases"])(
    "opens a ?tab=%s deep link without case_addons",
    (panel) => {
      mockEntitlements([])
      searchParamsValue = new URLSearchParams(`tab=${panel}`)
      renderView()

      expect(screen.getByTestId("panel-content")).toHaveTextContent(panel)
    }
  )

  it("switches panels from the digit shortcut without case_addons", () => {
    mockEntitlements([])
    renderView()

    fireEvent.keyDown(document.body, { key: "3" })

    expect(mockReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/cases/case-1?tab=tasks",
      { scroll: false }
    )
  })

  it.each([
    ["Tasks", "tasks"],
    ["Sub-cases", "sub-cases"],
  ])("keeps the %s panel open when embedded without a tab", (name, panel) => {
    mockEntitlements([])
    render(
      <TooltipProvider>
        <CasePanelView caseId="case-1" embedded />
      </TooltipProvider>
    )

    fireEvent.click(screen.getByRole("tab", { name }))

    expect(screen.getByTestId("panel-content")).toHaveTextContent(panel)
    expect(mockReplace).not.toHaveBeenCalled()
  })

  it("loads case tasks without case_addons", () => {
    mockEntitlements([])
    renderView()

    expect(mockUseCaseTasks).toHaveBeenCalledWith({
      caseId: "case-1",
      workspaceId: "ws-1",
    })
  })

  it.each([
    ["shows", "description", ["description"], true],
    ["hides by default", "description", null, false],
    ["hides outside the setting", "tasks", ["description"], false],
    ["does not repeat on the Comments tab", "comments", ["description"], false],
  ])("%s comments below the %s panel", (_label, panel, tabs, shown) => {
    mockEntitlements([])
    workspaceSettings = { case_comment_tabs: tabs as string[] | null }
    searchParamsValue = new URLSearchParams(`tab=${panel}`)
    renderView()

    expect(screen.getByTestId("panel-content")).toHaveTextContent(panel)
    expect(screen.queryByTestId("inline-comments") !== null).toBe(shown)
  })

  it("shows sidebar tasks above custom fields outside the Tasks tab and hides them on the Tasks tab", () => {
    mockEntitlements([])
    searchParamsValue = new URLSearchParams("tab=description")
    const { rerender } = render(
      <TooltipProvider>
        <CasePanelView caseId="case-1" />
      </TooltipProvider>
    )

    const tasksGroup = screen.getByTestId("sidebar-tasks-group")
    const fieldsGroup = screen.getByTestId("sidebar-fields-group")
    expect(
      Boolean(
        tasksGroup.compareDocumentPosition(fieldsGroup) &
          Node.DOCUMENT_POSITION_FOLLOWING
      )
    ).toBe(true)

    fireEvent.click(screen.getByRole("button", { name: "Open tasks" }))
    expect(mockReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/cases/case-1?tab=tasks",
      { scroll: false }
    )

    searchParamsValue = new URLSearchParams("tab=tasks")
    rerender(
      <TooltipProvider>
        <CasePanelView caseId="case-1" />
      </TooltipProvider>
    )

    expect(screen.queryByTestId("sidebar-tasks-group")).toBeNull()
    expect(screen.getByTestId("sidebar-fields-group")).toBeInTheDocument()
  })

  it("shows Properties as a separate 0 tab in embedded mode and hides details on other tabs", () => {
    mockEntitlements([])
    render(
      <TooltipProvider>
        <CasePanelView caseId="case-1" embedded />
      </TooltipProvider>
    )

    const tabs = screen.getAllByRole("tab")
    expect(tabs[0]).toHaveAccessibleName("Properties")
    expect(tabs[1]).toHaveAccessibleName("Description")

    expect(screen.getByTestId("panel-content")).toHaveTextContent("description")
    expect(screen.queryByText("Timestamps")).toBeNull()
    expect(screen.queryByTestId("sidebar-fields-group")).toBeNull()

    fireEvent.click(screen.getByRole("tab", { name: "Properties" }))
    expect(screen.queryByTestId("panel-content")).toBeNull()
    expect(screen.getByText("Timestamps")).toBeInTheDocument()
    expect(screen.getByTestId("sidebar-fields-group")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("tab", { name: "Comments" }))
    expect(screen.getByTestId("panel-content")).toHaveTextContent("comments")
    expect(screen.queryByText("Timestamps")).toBeNull()
  })

  it("handles 0-9 shortcuts in embedded mode only when enableShortcuts is set", () => {
    mockEntitlements([])
    const { rerender } = render(
      <TooltipProvider>
        <div role="dialog">
          <CasePanelView caseId="case-1" embedded />
        </div>
      </TooltipProvider>
    )

    fireEvent.keyDown(document.body, { key: "0" })
    expect(screen.getByTestId("panel-content")).toHaveTextContent("description")

    rerender(
      <TooltipProvider>
        <div role="dialog">
          <CasePanelView caseId="case-1" embedded enableShortcuts />
        </div>
      </TooltipProvider>
    )

    const tab = screen.getByRole("tab", { name: "Description" })
    fireEvent.keyDown(tab, { key: "0" })
    expect(screen.getByText("Timestamps")).toBeInTheDocument()

    fireEvent.keyDown(tab, { key: "2" })
    expect(screen.getByTestId("panel-content")).toHaveTextContent("comments")
  })

  it("does not show a Properties tab or bind 0 on the full case route", () => {
    mockEntitlements([])
    renderView()

    expect(screen.queryByRole("tab", { name: "Properties" })).toBeNull()
    fireEvent.keyDown(document.body, { key: "0" })
    expect(mockReplace).not.toHaveBeenCalled()
  })
})
