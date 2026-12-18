import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseViewRead } from "@/client"
import {
  type CaseViewEditor,
  CaseViewMenu,
} from "@/components/cases/case-view-switcher"
import { TooltipProvider } from "@/components/ui/tooltip"
import type { CaseViewControls } from "@/hooks/use-case-view-state"

const BUILTIN_ASSIGNED_TO_ME = {
  id: "assigned_to_me",
  kind: "builtin",
  name: "Assigned to me",
  visibility: "workspace",
  can_edit: false,
  pinned: false,
  query: { assignee_id: ["me"] },
} as unknown as CaseViewRead

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-1/cases",
}))
jest.mock("@/providers/scopes", () => ({
  useHasScope: () => true,
}))
jest.mock("@/hooks/use-case-views", () => ({
  useCaseViews: () => ({
    builtins: [BUILTIN_ASSIGNED_TO_ME],
    personal: [],
    shared: [],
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
          selectView: jest.fn(),
        },
      })
    )

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    await user.click(screen.getByText("All cases"))

    expect(controls.selectAllCases).toHaveBeenCalledTimes(1)
  })

  it("resets a modified active view when re-selected from the menu", async () => {
    const user = userEvent.setup()
    const { controls } = renderMenu(
      createControls({
        active: {
          viewId: "assigned_to_me",
          view: null,
          mapped: null,
          isLoading: false,
          isError: false,
          selectView: jest.fn(),
        },
        isModified: true,
      })
    )

    await user.click(screen.getByRole("button", { name: "Custom case views" }))
    await user.click(screen.getByText("Assigned to me"))

    expect(controls.reset).toHaveBeenCalledTimes(1)
    expect(controls.active.selectView).not.toHaveBeenCalled()
  })
})
