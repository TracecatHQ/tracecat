import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseViewRead } from "@/client"
import {
  type CaseViewEditor,
  CaseViewMenu,
} from "@/components/cases/case-view-switcher"
import { TooltipProvider } from "@/components/ui/tooltip"
import type { CaseViewControls } from "@/hooks/use-case-view-state"

const updateWorkspace = jest.fn().mockResolvedValue({})
let mockDefaultCaseViewId: string | null = null

const BUILTIN_ASSIGNED_TO_ME = {
  id: "assigned_to_me",
  kind: "builtin",
  name: "Assigned to me",
  visibility: "workspace",
  can_edit: false,
  pinned: false,
  query: { assignee_id: ["me"] },
} as unknown as CaseViewRead

const SHARED_TRIAGE = {
  id: "view-shared-1",
  kind: "custom",
  name: "High severity triage",
  visibility: "workspace",
  can_edit: true,
  pinned: false,
  query: {},
} as unknown as CaseViewRead

const PERSONAL_FILTER = {
  id: "view-personal-1",
  kind: "custom",
  name: "My filter",
  visibility: "personal",
  can_edit: true,
  pinned: false,
  query: {},
} as unknown as CaseViewRead

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-1/cases",
}))
jest.mock("@/providers/scopes", () => ({
  useHasScope: () => true,
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: {
      id: "workspace-1",
      settings: { default_case_view_id: mockDefaultCaseViewId },
    },
  }),
}))
jest.mock("@/lib/hooks", () => ({
  useWorkspaceSettings: () => ({
    updateWorkspace,
    isUpdating: false,
  }),
}))
jest.mock("@/hooks/use-case-views", () => ({
  useCaseViews: () => ({
    builtins: [BUILTIN_ASSIGNED_TO_ME],
    personal: [PERSONAL_FILTER],
    shared: [SHARED_TRIAGE],
    pinned: [],
    isLoading: false,
  }),
  useCaseViewMutations: () => ({
    deleteView: { mutateAsync: jest.fn() },
    pinView: { mutate: jest.fn() },
    unpinView: { mutate: jest.fn() },
  }),
}))

function createControls(
  overrides: Partial<CaseViewControls> = {}
): CaseViewControls {
  return {
    active: {
      viewId: null,
      view: null,
      mapped: null,
      isLoading: false,
      isError: false,
      isUsingDefault: false,
      selectView: jest.fn(),
    },
    isModified: false,
    save: jest.fn(),
    saveAsNew: jest.fn(),
    reset: jest.fn(),
    selectAllCases: jest.fn(),
    isSaving: false,
    saveBlockedReason: null,
    ...overrides,
  }
}

function createEditor(): CaseViewEditor {
  return { mode: null, open: jest.fn(), close: jest.fn() }
}

function renderMenu(
  controls: CaseViewControls,
  editor: CaseViewEditor = createEditor()
) {
  render(
    <TooltipProvider>
      <CaseViewMenu
        workspaceId="workspace-1"
        controls={controls}
        editor={editor}
      />
    </TooltipProvider>
  )
  return { controls, editor }
}

beforeEach(() => {
  jest.clearAllMocks()
  mockDefaultCaseViewId = null
})

describe("CaseViewMenu", () => {
  it("calls selectAllCases even when All cases is already active", async () => {
    const user = userEvent.setup()
    const { controls, editor } = renderMenu(createControls())

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    await user.click(screen.getByText("All cases"))

    expect(controls.selectAllCases).toHaveBeenCalledTimes(1)
    expect(controls.active.selectView).not.toHaveBeenCalled()
    expect(editor.close).toHaveBeenCalledTimes(1)
  })

  it("calls selectAllCases when switching back from another view", async () => {
    const user = userEvent.setup()
    const { controls } = renderMenu(
      createControls({
        active: {
          viewId: "assigned_to_me",
          view: null,
          mapped: null,
          isLoading: false,
          isError: false,
          isUsingDefault: false,
          selectView: jest.fn(),
        },
      })
    )

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    await user.click(screen.getByText("All cases"))

    expect(controls.selectAllCases).toHaveBeenCalledTimes(1)
  })

  it("resets the active view when re-selected from the menu", async () => {
    const user = userEvent.setup()
    const { controls } = renderMenu(
      createControls({
        active: {
          viewId: "assigned_to_me",
          view: null,
          mapped: null,
          isLoading: false,
          isError: false,
          isUsingDefault: false,
          selectView: jest.fn(),
        },
        isModified: false,
      })
    )

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    await user.click(screen.getByText("Assigned to me"))

    expect(controls.reset).toHaveBeenCalledTimes(1)
    expect(controls.active.selectView).not.toHaveBeenCalled()
  })

  it("opens the action menu on right-clicking the view name text and from the overflow button", async () => {
    const user = userEvent.setup()
    renderMenu(createControls())

    await user.click(screen.getByRole("button", { name: "Custom case views" }))

    // Right-click directly on the view name text (customer-reported bug)
    const viewNameText = screen.getByText("My filter")
    fireEvent.contextMenu(viewNameText)
    expect(await screen.findByText("Delete")).toBeInTheDocument()
    expect(screen.getByText("Edit...")).toBeInTheDocument()

    // Dismiss context menu and verify the hover/overflow `...` button opens the same actions
    await user.keyboard("{Escape}")
    await user.click(
      screen.getByRole("button", {
        name: "View actions for High severity triage",
      })
    )
    expect(await screen.findByText("Set as default")).toBeInTheDocument()
    await user.click(screen.getByText("Set as default"))

    await waitFor(() =>
      expect(updateWorkspace).toHaveBeenCalledWith({
        settings: { default_case_view_id: "view-shared-1" },
      })
    )
  })

  it("shows Default badge and allows removing default on the current default view", async () => {
    mockDefaultCaseViewId = "assigned_to_me"
    const user = userEvent.setup()
    renderMenu(createControls())

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    expect(screen.getByText("Default")).toBeInTheDocument()

    await user.click(
      screen.getByRole("button", { name: "View actions for Assigned to me" })
    )
    await user.click(await screen.findByText("Remove as default"))

    await waitFor(() =>
      expect(updateWorkspace).toHaveBeenCalledWith({
        settings: { default_case_view_id: null },
      })
    )
  })
})
